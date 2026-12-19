#!/bin/bash
# OtoDock baseline dev tooling installer.
#
# Single source of truth for what the host must have installed for OtoDock
# agent sandboxes to function. Read by:
#
#   - `satellite/install.sh`     (satellite hosts — calls this before pairing)
#   - the platform `Dockerfile`  (Docker deployments — baked into the image via RUN)
#   - `scripts/dev-setup.sh`     (the bare-metal dev bootstrap)
#
# (A bare-metal platform `setup.sh` install path is planned but not yet wired.)
#
# Tools installed: see the tier lists below for the canonical set;
# version sources: `VERSIONS.md` for pinned tools, distro default for the rest.
#
# Tier 1 — coding essentials:  git, gh, python+pipx+uv, node+npm+pnpm,
#                              curl, wget, jq, ripgrep, tree, make, gcc,
#                              build-essential, ca-certificates, gnupg,
#                              openssh-client, bubblewrap, Bun (Linux)
# Tier 2 — document inspection: poppler-utils, sqlite3
# Required (Linux):            passt (pasta) + iproute2 (network isolation)
# Optional (Linux):            xfsprogs, hard storage quotas
# Every OS:                    sympy in the agents' python
# CLIs:                        claude (Anthropic), codex (OpenAI) — via npm
# Git credential helper:       /usr/local/bin/oto-git-credential-helper +
#                              `/etc/gitconfig` wiring (on macOS Homebrew's
#                              bin and etc/gitconfig) so sandboxed `git`
#                              consults `GH_TOKEN` (from manifest
#                              `env_injection`) for github.com URLs.
#
# Idempotent — re-running installs what is missing, upgrades an older uv or pnpm
# (a newer one stays), builds the pinned pasta where the host's is older than the
# floor, moves Bun and the two CLIs to their exact pins, and lets
# apt bring its packages to the distro's current version; Node and sympy are
# left once present. On macOS `brew install` brings each formula to brew's
# current version.
# Auto-detects EUID: if root, runs apt/cmds directly; else prefixes with sudo.
#
# Usage:
#     bash scripts/install-baseline-tools.sh           # as user (uses sudo)
#     sudo bash scripts/install-baseline-tools.sh      # as root
#     SKIP_TIER_2=true bash scripts/install-baseline-tools.sh   # skip heavy tools
#
# Optional --restart flag: when given, restarts otodock-proxy +
# otodock-phone systemd services after install (if they exist). Default:
# prints clear restart instructions but doesn't actually restart, so the
# script is safe to call during Docker build / fresh install / dev box
# where the user controls service lifecycle.
#
# Note on MCP self-containment: this script installs *base* python3 + node
# only. MCPs are fully self-contained — each MCP has its own venv (bound
# to system python OR a uv-downloaded version like ha-mcp's 3.13) and its
# own node_modules. Bumping base python/node does NOT break installed MCPs
# at the dependency level; only native bindings (rare) might need
# `npm rebuild`.

set -euo pipefail

# --- Colors ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info() { echo -e "${BLUE}[INFO]${NC} $1"; }
ok() { echo -e "${GREEN}[OK]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
err() { echo -e "${RED}[ERROR]${NC} $1" >&2; }

# --- sudo auto-detect ---
# Inside a Docker RUN (root), there's no sudo and no need for it.
# On a bare-metal host (non-root user), prefix with sudo.
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

# --- OS detection ---
OS="$(uname -s)"
case "$OS" in
    Linux)  OS_TYPE="linux" ;;
    Darwin) OS_TYPE="macos" ;;
    *)      err "Unsupported OS: $OS"; exit 1 ;;
esac

# --- Opt-out env vars (CI / pre-baked image testing) ---
SKIP_TIER_1="${SKIP_TIER_1:-false}"
SKIP_TIER_2="${SKIP_TIER_2:-false}"
SKIP_CLAUDE_CLI="${SKIP_CLAUDE_CLI:-false}"
SKIP_CODEX_CLI="${SKIP_CODEX_CLI:-false}"
SKIP_CREDENTIAL_HELPER="${SKIP_CREDENTIAL_HELPER:-false}"
# Where pasta comes from when the host's is absent or below the floor:
# auto (build the pinned release, else fall back to what the distro offers),
# required (build it or fail: the Docker image), distro (no build or download).
OTODOCK_PASST_BUILD="${OTODOCK_PASST_BUILD:-auto}"
# macOS: the platform's Python minor (a test holds it equal to VERSIONS.md's
# PYTHON_VERSION), brew's standard places, and Homebrew's own installer.
OTODOCK_PYTHON_MINOR="${OTODOCK_PYTHON_MINOR:-3.13}"
BREW_CANDIDATES="${BREW_CANDIDATES:-/opt/homebrew/bin/brew /usr/local/bin/brew}"
HOMEBREW_INSTALL_COMMIT="${HOMEBREW_INSTALL_COMMIT:-f51df25fab7edc69fc5912cca126462bb64a6b9c}"
HOMEBREW_INSTALL_SHA256="${HOMEBREW_INSTALL_SHA256:-f51df25fab7edc69fc5912cca126462bb64a6b9c:34090c61925f5d5c4caca7f1f7089efac33056b1603b4d62b4671d8d22f28fb3}"
HOMEBREW_INSTALL_URL="${HOMEBREW_INSTALL_URL:-https://raw.githubusercontent.com/Homebrew/install/$HOMEBREW_INSTALL_COMMIT/install.sh}"

# --- Auto-restart flag ---
RESTART_PLATFORM=false
for arg in "$@"; do
    case "$arg" in
        --restart) RESTART_PLATFORM=true ;;
        --help|-h)
            sed -n '/^# Usage:/,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'
            exit 0
            ;;
    esac
done

# Where to find the credential helper script — relative to this file's dir.
# Works for repo-local runs (scripts/install-baseline-tools.sh next to
# scripts/oto-git-credential-helper). For curl-piped runs (the installer
# fetched over HTTP) the calling script must fetch the helper separately.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CREDENTIAL_HELPER_SRC="$SCRIPT_DIR/oto-git-credential-helper"
CREDENTIAL_HELPER_DST="/usr/local/bin/oto-git-credential-helper"

# True when version $1 is older than $2 (an equal version is not older).
_older() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -1)" = "$1" ]; }
# A version for a message: "0" marks a copy whose --version said nothing.
_shown() { if [ "$1" = 0 ]; then echo "(no version)"; else echo "$1"; fi; }

# ──────────────────────────────────────────────────────────────────────
# Linux (Debian/Ubuntu) — apt path
# ──────────────────────────────────────────────────────────────────────

install_linux_tier_1() {
    info "Tier 1 — coding essentials (apt)..."

    if ! command -v apt-get &>/dev/null; then
        err "apt-get not found — this script supports Debian/Ubuntu only."
        err "See the tier lists at the top of this script for the packages to install manually."
        exit 1
    fi

    # gh apt repo — only add if missing
    if [ ! -f /etc/apt/sources.list.d/github-cli.list ]; then
        info "Adding GitHub CLI apt repo..."
        $SUDO mkdir -p -m 755 /etc/apt/keyrings
        wget -qO- https://cli.github.com/packages/githubcli-archive-keyring.gpg \
            | $SUDO tee /etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null
        $SUDO chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
            | $SUDO tee /etc/apt/sources.list.d/github-cli.list > /dev/null
    fi

    info "apt-get update + install Tier 1..."
    $SUDO apt-get update -qq
    $SUDO apt-get install -y --no-install-recommends \
        git gh \
        python3 python3-pip python3-venv pipx \
        curl wget jq ripgrep tree \
        make gcc build-essential \
        ca-certificates gnupg \
        openssh-client \
        bubblewrap

    # Node.js — NodeSource repo pinned to the platform's major (NODE_VERSION,
    # keep in sync with VERSIONS.md; apt floats within the major). Ubuntu/Debian's
    # own
    # `nodejs` package is far too old for the CLIs (min Node 22). Without
    # this, a FRESH machine has no npm and every npm-dependent step below
    # (pnpm + the claude/codex CLI installs) falls over with "npm not
    # present" — first hit on a fresh dev-VM satellite pairing. Same keyring
    # pattern as the gh repo above; idempotent.
    local node_ver="${NODE_VERSION:-26.13.1}"
    local node_major="${node_ver%%.*}"
    if ! command -v npm &>/dev/null; then
        info "Adding NodeSource apt repo (node ${node_major}.x)..."
        $SUDO mkdir -p -m 755 /etc/apt/keyrings
        wget -qO- https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
            | $SUDO gpg --dearmor --yes -o /etc/apt/keyrings/nodesource.gpg
        $SUDO chmod go+r /etc/apt/keyrings/nodesource.gpg
        echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${node_major}.x nodistro main" \
            | $SUDO tee /etc/apt/sources.list.d/nodesource.list > /dev/null
        $SUDO apt-get update -qq
        $SUDO apt-get install -y nodejs
    fi

    # uv — system-wide so sandboxed agents see it (HOME isn't mounted in
    # bwrap, so ~/.local/bin/uv would be invisible to the agent). PINNED to an
    # exact version (uv is 0.x and moves fast — an unpinned `latest` would make
    # installs/images non-reproducible). Keep UV_VERSION in sync with VERSIONS.md;
    # the Docker build runs this BEFORE VERSIONS.md is copied in, so the default
    # is carried here (same as the claude/codex pins below).
    # An installed uv older than the pin is upgraded (as the CLIs are below); a
    # newer one is left alone. The version that decides is /usr/local/bin/uv's,
    # the copy this script owns and the sandboxes see, else the one on PATH,
    # which is then copied in when it is at or above the pin: the sandboxes
    # mount /usr and never $HOME, so /usr/local/bin/uv must exist either way.
    # A copy that does not run without $HOME is removed and the pin installed.
    # The install itself also replaces the installing user's ~/.local/bin/uv:
    # pipx --force takes that path whatever sits there.
    local uv_ver="${UV_VERSION:-0.13.7}" uv_have="" uv_bin="/usr/local/bin/uv"
    local uv_install=true uv_clean=""
    [ -x "$uv_bin" ] || uv_bin="$(command -v uv 2>/dev/null || true)"
    if [ -n "$uv_bin" ]; then uv_have="$(_cli_ver "$uv_bin")"; uv_have="${uv_have:-0}"; fi
    if [ -n "$uv_have" ] && ! _older "$uv_have" "$uv_ver"; then
        uv_install=false
        [ "$uv_have" = "$uv_ver" ] || warn "uv ${uv_have} is newer than the pin ${uv_ver} — left as it is"
        if [ "$uv_bin" != /usr/local/bin/uv ]; then
            # A real file, as below; uvx is taken from beside the PATH uv.
            info "Copying uv ${uv_have} from ${uv_bin} to /usr/local/bin..."
            for _b in uv uvx; do
                src="${uv_bin%/*}/$_b"
                [ -e "$src" ] || continue
                $SUDO install -m 0755 "$(readlink -f "$src")" "/usr/local/bin/$_b" \
                    || warn "could not copy $_b into /usr/local/bin"
            done
            # The copy must run as a sandbox runs it, with no $HOME and a
            # system PATH. A version manager's shim (mise's resolves to the
            # mise binary, asdf's is a script that needs ASDF_DIR) passes the
            # check above on the host and fails here; it is removed so that a
            # re-run judges the PATH uv again, and the pin goes in instead.
            uv_clean="$({ env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/nonexistent \
                /usr/local/bin/uv --version </dev/null 2>/dev/null \
                | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1; } || true)"
            if [ "$uv_clean" != "$uv_have" ]; then
                warn "uv copied from ${uv_bin} does not run without \$HOME (a version manager's shim?) — installing the pin instead"
                $SUDO rm -f /usr/local/bin/uv /usr/local/bin/uvx
                uv_have=""; uv_install=true
            fi
        fi
    fi
    if [ "$uv_install" = true ]; then
        info "Installing uv ${uv_ver}${uv_have:+ over $(_shown "$uv_have")} to /usr/local/bin..."
        # A plain pipx install, then a COPY of the binaries into /usr/local/bin
        # — never a link: the runtime user routinely differs from the
        # installing one (the Docker image builds as root but runs as uid 1000;
        # the bwrap sandbox mounts /usr but not $HOME or /opt), so a link into
        # $HOME or into `pipx --global`'s /opt/pipx is unreachable to agents.
        # uv/uvx are self-contained static binaries → a copy runs anywhere.
        # `install` replaces the destination, where `cp` would write through a
        # link left there by an earlier `pipx --global`.
        if pipx install --force "uv==${uv_ver}"; then
            for _b in uv uvx; do
                src="${PIPX_BIN_DIR:-$HOME/.local/bin}/$_b"
                [ -e "$src" ] || continue
                $SUDO install -m 0755 "$(readlink -f "$src")" "/usr/local/bin/$_b" \
                    || warn "could not copy $_b into /usr/local/bin"
            done
            hash -r
            _verify_resolved_cli "uv" "uv" "$uv_ver"
        elif [ -n "$uv_have" ]; then
            warn "uv ${uv_ver} did not install — $(_shown "$uv_have") stays"
        else
            err "uv ${uv_ver} did not install"; exit 1
        fi
    fi

    # pnpm — needs npm to bootstrap. PINNED to an exact version (keep
    # PNPM_VERSION in sync with VERSIONS.md; a new major is a deliberate bump),
    # with the uv rule above: absent or older is installed, newer is left alone.
    # --allow-scripts: pnpm 12's install step puts its native binary at the bin
    # path; npm 12 skips it by default and leaves a shim that needs Node.
    local pnpm_ver="${PNPM_VERSION:-12.16.1}" pnpm_have=""
    if command -v pnpm &>/dev/null; then pnpm_have="$(_cli_ver pnpm)"; pnpm_have="${pnpm_have:-0}"; fi
    if ! command -v npm &>/dev/null; then
        warn "npm not present — install Node ${node_major} LTS first, then re-run for pnpm."
    elif [ -n "$pnpm_have" ] && ! _older "$pnpm_have" "$pnpm_ver"; then
        [ "$pnpm_have" = "$pnpm_ver" ] || warn "pnpm ${pnpm_have} is newer than the pin ${pnpm_ver} — left as it is"
    elif [ -z "$pnpm_have" ]; then
        info "Installing pnpm ${pnpm_ver} via npm..."
        $(_npm_sudo) npm install -g --allow-scripts=pnpm "pnpm@${pnpm_ver}"
    elif info "Upgrading pnpm $(_shown "$pnpm_have") → ${pnpm_ver} via npm..." \
            && $(_npm_sudo) npm install -g --allow-scripts=pnpm "pnpm@${pnpm_ver}"; then
        hash -r
        _verify_resolved_cli "pnpm" "pnpm" "$pnpm_ver"
    else
        warn "pnpm ${pnpm_ver} did not install — $(_shown "$pnpm_have") stays"
    fi

    ok "Tier 1 installed"
}

install_bun() {
    # Bun — the runtime of app servers (apps with a server/ folder). The
    # proxy bind-mounts the binary into each app's sandbox, so it must be a
    # real file under /usr/local/bin (HOME is never mounted). PINNED exactly
    # (keep BUN_VERSION in sync with VERSIONS.md; the Docker build runs this
    # before VERSIONS.md is copied in, so the default is carried here). The
    # release zip is fetched straight from GitHub: no curl-pipe-bash, no rc
    # edits, the same bytes on every host.
    local bun_ver="${BUN_VERSION:-1.4.4}" sum
    if command -v bun &>/dev/null && [ "$(bun --version 2>/dev/null)" = "$bun_ver" ]; then
        ok "bun ${bun_ver} already installed"
        return 0
    fi
    local arch
    case "$(dpkg --print-architecture 2>/dev/null || uname -m)" in
        amd64|x86_64)  arch="x64" ;;
        arm64|aarch64) arch="aarch64" ;;
        *) warn "no Bun build for this architecture — app servers will not start"; return 0 ;;
    esac
    # The default x64 build needs AVX2; older CPUs take the -baseline build.
    if [ "$arch" = "x64" ] && ! grep -q avx2 /proc/cpuinfo 2>/dev/null; then
        arch="x64-baseline"
    fi
    case "$arch" in
        x64) sum="${BUN_SHA256_LINUX_X64:-1.4.4:bf8ccbfb2b0b80159e0f9a6d15c55317add8077534dbc6130a3edb52fccb395c}" ;;
        x64-baseline) sum="${BUN_SHA256_LINUX_X64_BASELINE:-1.4.4:e0446eb55995772eb9894bebae9a6be368d985a8b9271ee124486f9946eedd76}" ;;
        *) sum="${BUN_SHA256_LINUX_AARCH64:-1.4.4:baa6bb36f51d6e58561e02bbea825038a9df454f673d6d776e8bbf86f8c7850e}" ;;
    esac
    local url="https://github.com/oven-sh/bun/releases/download/bun-v${bun_ver}/bun-linux-${arch}.zip"
    local tmp
    tmp="$(mktemp -d)"
    info "Installing bun ${bun_ver} (${arch}) to /usr/local/bin..."
    if ! curl -fsSL "$url" -o "$tmp/bun.zip"; then
        warn "bun download failed (${url}) — app servers will not start until it is installed"
    elif _download_matches "$tmp/bun.zip" "$sum" "$bun_ver" "Bun" \
        && python3 -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$tmp/bun.zip" "$tmp"; then
        $SUDO install -m 0755 "$tmp/bun-linux-${arch}/bun" /usr/local/bin/bun
        ok "bun $(bun --version 2>/dev/null || echo "$bun_ver") installed"
    fi
    rm -rf "$tmp"
    # The image takes no Bun but the pinned one.
    if [ "$OTODOCK_PASST_BUILD" = required ] && [ "$(bun --version 2>/dev/null)" != "$bun_ver" ]; then exit 1; fi
}

# A download runs or is installed only when its SHA-256 is the one VERSIONS.md
# names for its version: $2 is "<version>:<sha256>", $3 the version in use.
_download_matches() {
    local sum
    if command -v sha256sum >/dev/null 2>&1; then sum="$(sha256sum "$1")"; else sum="$(shasum -a 256 "$1")"; fi
    [ "${2%%:*}" = "$3" ] && [ "${sum%% *}" = "${2#*:}" ] && return 0
    err "The download of $4 is not the file this version of OtoDock expects, so it was not installed. Run this command again. If it says this again, OtoDock needs an update."
    return 1
}

install_linux_tier_2() {
    info "Tier 2 — document inspection utilities (apt)..."
    # poppler-utils for PDF bash inspection, sqlite3 for embedded DB
    # work. Office / PDF / image editing live in file-tools-mcp; video
    # work lives in video-mcp.
    $SUDO apt-get install -y --no-install-recommends \
        poppler-utils sqlite3
    ok "Tier 2 installed"
}

install_netns_tools() {
    # REQUIRED — sandbox network isolation is always on. `passt` provides
    # `pasta`, which wraps every local agent sandbox in an isolated network
    # namespace; `iproute2` provides `ip` for the in-netns route blackholes.
    # The machine that runs the sessions checks at its start (sandbox_render.py,
    # preflight): it runs none when either is missing and notes a pasta older
    # than PASST_MIN_VERSION, so install it now. See VERSIONS.md (PASST_VERSION).
    # A pasta at or above the floor stays; else the distro's passt when its
    # candidate is at or above it (Ubuntu 24.04, Debian 13); else the pinned
    # release is BUILT from its git tag (Debian 12, Ubuntu 22.04, the image):
    # passt.top keeps no versioned static build and none for aarch64. The
    # defaults follow VERSIONS.md (the Docker build runs this before it).
    local passt_ver="${PASST_VERSION:-2026_10_02.cba3570}"
    local passt_min="${PASST_MIN_VERSION:-2023_12_30}"
    local passt_commit="cba357068dc586e7540971eb40bb56c5e62c4de1"
    info "Required — network-isolation tools (passt + iproute2)..."
    $SUDO apt-get install -y --no-install-recommends iproute2 || {
        err "iproute2 (ip) is required for sandbox network isolation."; exit 1; }

    local have candidate
    have="$(_passt_date "$(pasta --version 2>/dev/null | head -1)")"
    if [ -n "$have" ] && ! _older "$have" "$passt_min"; then
        ok "pasta already present ($(pasta --version 2>&1 | head -1))"
        return
    fi
    candidate="$(apt-cache policy passt 2>/dev/null | sed -n 's/^ *Candidate: *//p')"
    if [ "$OTODOCK_PASST_BUILD" != required ] && [ -n "$(_passt_date "$candidate")" ] \
            && ! _older "$(_passt_date "$candidate")" "$passt_min" \
            && $SUDO apt-get install -y --no-install-recommends passt && command -v pasta >/dev/null 2>&1; then
        ok "passt installed — $(pasta --version 2>&1 | head -1)"
        return
    fi
    if [ "$OTODOCK_PASST_BUILD" != distro ]; then
        info "Building pasta ${passt_ver} from its release tag (the distro offers ${candidate:-no passt}, the floor is ${passt_min})..."
        if _build_pinned_passt "$passt_ver" "$passt_commit"; then
            ok "pasta installed — $(pasta --version 2>&1 | head -1)"; return
        fi
        [ "$OTODOCK_PASST_BUILD" = required ] && {
            err "pasta ${passt_ver} did not build, and this install takes no other (OTODOCK_PASST_BUILD=required)."; exit 1; }
    fi

    # The fallbacks a host had before the pinned build: the pasta it has, then
    # what the distro offers. Upstream's moving build is never taken.
    if [ -n "$have" ] || command -v pasta >/dev/null 2>&1; then
        warn "pasta $(pasta --version 2>&1 | head -1) stays, below the floor ${passt_min}"; return
    fi
    if $SUDO apt-get install -y --no-install-recommends passt 2>/dev/null && command -v pasta >/dev/null 2>&1; then
        warn "passt installed from the distro — $(pasta --version 2>&1 | head -1), below the floor ${passt_min}"; return
    fi
    # distro (a paired machine's bootstrap): such a host runs no agent
    # sandbox, so a missing pasta is no reason to fail.
    if [ "$OTODOCK_PASST_BUILD" = distro ]; then
        warn "no pasta on this host (OTODOCK_PASST_BUILD=distro): an agent sandbox here cannot start"; return
    fi
    err "pasta could not be built here, so agent sandboxes cannot start on this computer. The lines above say why."
    exit 1
}

# The build date of a passt version: YYYY_MM_DD of an upstream tag, a git
# build (2026_06_11.a9c61ff-31-g...) or a Debian version (0.0~git20230309...).
_passt_date() {
    if [[ "$1" =~ ([0-9]{4})_([0-9]{2})_([0-9]{2}) ]] || [[ "$1" =~ git([0-9]{4})([0-9]{2})([0-9]{2}) ]]; then
        echo "${BASH_REMATCH[1]}_${BASH_REMATCH[2]}_${BASH_REMATCH[3]}"
    fi
}

# passt into /usr/local/bin, pasta linked to it (argv0 picks the mode), and its AVX2 build when given
# first (passt execs "<its path>.avx2" on an AVX2 CPU; else a stale one goes): each copied beside, so a
# failed copy keeps the old one, then the old static layout (pasta the file, passt a link) is replaced.
_install_passt() {
    if [ -n "${2:-}" ]; then $SUDO install -m 0755 "$2" /usr/local/bin/passt.avx2.new \
        && $SUDO mv /usr/local/bin/passt.avx2.new /usr/local/bin/passt.avx2 || return 1; else $SUDO rm -f /usr/local/bin/passt.avx2; fi
    $SUDO install -m 0755 "$1" /usr/local/bin/passt.new && $SUDO rm -f /usr/local/bin/pasta /usr/local/bin/passt \
        && $SUDO mv /usr/local/bin/passt.new /usr/local/bin/passt && $SUDO ln -sf passt /usr/local/bin/pasta && hash -r
}

# Clone the release tag (the pinned commit, or for another tag one its short sha prefixes) and build it, with
# passt.avx2 on x86_64 (the only one upstream has it for), with Tier 1's C toolchain; the licence texts and
# the source tarball (GPL-2.0) go to /usr/local/share/doc/passt.
_build_pinned_passt() {
    local ver="$1" commit="$2" tmp head built=1 avx2=""
    tmp="$(mktemp -d)"; [ "$(uname -m)" = x86_64 ] && avx2="passt.avx2"
    if git -c advice.detachedHead=false clone -q --depth 1 --branch "$ver" https://passt.top/passt "$tmp/passt"; then
        head="$(git -C "$tmp/passt" rev-parse HEAD)"
        if [[ "$commit" == "${ver##*.}"* && "$head" != "$commit" ]] || [[ "$head" != "${ver##*.}"* ]]; then
            err "passt ${ver} resolves to commit ${head}, not the pinned one"
        elif make -s -C "$tmp/passt" passt $avx2 >/dev/null && _install_passt "$tmp/passt/passt" "${avx2:+$tmp/passt/$avx2}"; then
            $SUDO install -d /usr/local/share/doc/passt
            git -C "$tmp/passt" archive --format=tar.gz --prefix="passt-${ver}/" -o "$tmp/passt-${ver}.tar.gz" HEAD
            $SUDO install -m 0644 "$tmp/passt/LICENSES/"*.txt "$tmp/passt-${ver}.tar.gz" /usr/local/share/doc/passt/
            printf 'passt %s, built from https://passt.top/passt at commit %s. Its source is passt-%s.tar.gz.\nLicensed GPL-2.0-or-later, some files BSD-3-Clause (the texts beside this file).\n' \
                "$ver" "$head" "$ver" | $SUDO tee /usr/local/share/doc/passt/SOURCE > /dev/null
            built=0
        fi
    fi
    rm -rf "$tmp"
    return "$built"
}

install_quota_tools() {
    # OPTIONAL — for HARD storage-quota enforcement. `xfsprogs` provides
    # `xfs_quota`, which assigns project IDs + limits on a project-quota XFS
    # mount. Hard enforcement auto-activates only when the data dir is on such a
    # mount (we never create an image or reconfigure a host fs); otherwise the
    # soft tier (measure + warn) runs. Best-effort: a distro that ships nothing
    # must NOT fail the baseline — the proxy degrades to soft + logs one line.
    info "Optional — storage-quota tools (xfsprogs)..."
    if $SUDO apt-get install -y --no-install-recommends xfsprogs 2>/dev/null; then
        ok "xfsprogs installed — xfs_quota available for hard storage-quota enforcement"
    else
        warn "xfsprogs not installed — hard storage quotas need it (xfs_quota)."
        warn "  Skipped — the soft (measurement + warnings) tier still works everywhere."
    fi
}

# ──────────────────────────────────────────────────────────────────────
# macOS — brew path (Homebrew installed when missing)
# ──────────────────────────────────────────────────────────────────────

install_macos_all() {
    info "macOS — installing via Homebrew..."
    # Homebrew refuses root, and all of this is the pairing person's own.
    [ "$(id -u)" -ne 0 ] || {
        err "Run the installer as yourself, not as root. Homebrew does not run as root."; exit 1; }
    local brew_bin; brew_bin="$(_find_brew)" || { _install_homebrew; brew_bin="$(_find_brew)" || _brew_failed; }
    # An SSH command runs no login shell: brew's bin goes on this run's PATH.
    eval "$("$brew_bin" shellenv)"; hash -r
    xcode-select -p >/dev/null 2>&1 || {
        err "Apple's Command Line Tools are missing. Run 'xcode-select --install', then pair again."; exit 1; }
    # python@<minor>, the platform's own, runs the satellite and its MCPs.
    brew install git gh python "python@${OTODOCK_PYTHON_MINOR}" uv node pnpm jq ripgrep tree make \
        || warn "Some Tier 1 brew installs failed — check output."
    if [ "$SKIP_TIER_2" != "true" ]; then
        brew install poppler sqlite || warn "Some Tier 2 brew installs failed — check output."
    fi
    ok "macOS install complete"
}

_find_brew() {
    local b
    for b in "$(command -v brew 2>/dev/null || true)" $BREW_CANDIDATES; do
        if [ -n "$b" ] && [ -x "$b" ]; then echo "$b"; return 0; fi
    done
    return 1
}

# Homebrew's installer, unattended: sudo once and kept fresh, downloaded first,
# stdin closed (under `curl … | bash` it would read this script).
_install_homebrew() {
    info "Homebrew is not installed. Installing it now (your password is asked once)..."
    { $SUDO -n true 2>/dev/null || $SUDO -v; } || {
        err "Installing Homebrew needs an administrator account and its password. Install it from https://brew.sh, then pair again."; exit 1; }
    # The loop ends with this script, also on Ctrl-C (it ignores SIGINT itself).
    ( while kill -0 "$$" 2>/dev/null; do $SUDO -n true 2>/dev/null; sleep 60; done ) >/dev/null 2>&1 &
    local keep=$! tmp rc=0; disown "$keep" 2>/dev/null || true  # no "Terminated" line
    tmp="$(mktemp -d)"
    if ! curl -fsSL -o "$tmp/install.sh" "$HOMEBREW_INSTALL_URL"; then
        rc=1; err "Could not download Homebrew's installer from $HOMEBREW_INSTALL_URL"
    elif _download_matches "$tmp/install.sh" "$HOMEBREW_INSTALL_SHA256" "$HOMEBREW_INSTALL_COMMIT" "Homebrew's installer"; then
        NONINTERACTIVE=1 /bin/bash "$tmp/install.sh" </dev/null || rc=$?
    else
        rc=2
    fi
    kill "$keep" 2>/dev/null || true
    rm -rf "$tmp"
    [ "$rc" -ne 2 ] || exit 1
    [ "$rc" -eq 0 ] || _brew_failed
    ok "Homebrew installed"
}
_brew_failed() { err "Homebrew did not install. Install it from https://brew.sh, then pair again."; exit 1; }
# ──────────────────────────────────────────────────────────────────────
# sympy — symbolic maths in the agents' python (the file-tools maths
# workflow: transcribe LaTeX → compute → write equations back). The agent
# sandbox binds the system python and its $HOME is a per-session tmpfs, so
# an on-demand `pip install --user sympy` evaporates every session — bake
# it into the environment instead. Keep SYMPY_VERSION in sync with
# VERSIONS.md.
# ──────────────────────────────────────────────────────────────────────

install_sympy() {
    local sympy_ver="${SYMPY_VERSION:-1.14.0}"
    if ! command -v python3 &>/dev/null; then
        warn "python3 not present — skipping sympy."
        return 0
    fi
    if python3 -c "import sympy" &>/dev/null; then
        ok "sympy already importable"
        return 0
    fi
    info "Installing sympy ${sympy_ver}..."
    # A Mac session runs as the person (no sandbox): the user site of brew's
    # python3. Brew has no sympy formula and refuses a plain pip (PEP 668).
    if [ "$OS_TYPE" = "macos" ]; then
        python3 -m pip install --quiet --user --break-system-packages "sympy==${sympy_ver}" \
            && ok "sympy ${sympy_ver} installed via pip (your user site)" \
            || warn "Could not install sympy — agents can still 'pip install sympy' per session."
        return 0
    fi
    # pip first, WITH $SUDO: lands in the system site of whatever `python3`
    # resolves to (notably the Docker image's /usr/local python). Without
    # sudo, pre-PEP-668 pips silently fall back to the installing user's
    # ~/.local — invisible to the bwrap sandbox (HOME isn't mounted).
    # Externally-managed pythons (PEP 668: Debian/Ubuntu apt python,
    # Homebrew python) refuse even under sudo — fall back to the distro
    # package there (its version floats with the distro; presence beats an
    # exact pin for a maths library).
    if $SUDO python3 -m pip install --quiet "sympy==${sympy_ver}" 2>/dev/null; then
        ok "sympy ${sympy_ver} installed via pip"
    elif [ "$OS_TYPE" = "linux" ] \
        && $SUDO apt-get install -y --no-install-recommends python3-sympy; then
        ok "sympy installed via apt (python3-sympy)"
    else
        warn "Could not install sympy — agents can still 'pip install sympy' per session."
    fi
}


# ──────────────────────────────────────────────────────────────────────
# CLIs — claude + codex (via npm globals on both Linux and macOS)
# ──────────────────────────────────────────────────────────────────────

# Pinned CLI versions (VERSIONS.md's CLAUDE_CODE_VERSION / CODEX_VERSION): the
# platform runs a verified CLI. Every Docker image installs these defaults (it
# runs this script before VERSIONS.md is copied in; a pairing or a bare-metal
# run may override them by the env vars), and
# proxy/tests/execution/test_engine_descriptor.py holds them equal to the rows.
CLAUDE_CODE_VERSION="${CLAUDE_CODE_VERSION:-2.1.346}"
CODEX_VERSION="${CODEX_VERSION:-0.177.4}"

# The bare x.y.z of a CLI's --version ("2.1.177 (Claude Code)", "codex-cli
# 0.139.0"). Never fails under set -e, never waits on stdin (a corepack shim).
_cli_ver() { { "$1" --version </dev/null 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1; } || true; }

# After an install, verify what the shell NOW resolves: another copy earlier on
# PATH (a vendor's standalone install in ~/.local/bin) would leave the upgrade
# changing nothing for whatever spawns "$bin". Every copy is listed, versioned.
_verify_resolved_cli() {
    local label="$1" bin="$2" want="$3"
    local now; now="$(_cli_ver "$bin")"
    if [ "$now" = "$want" ]; then
        ok "${label} resolves at pinned ${want}"
        return 0
    fi
    warn "${label}: '${bin}' still resolves ${now:-nothing} — want ${want}."
    warn "Another install shadows the pinned copy on PATH:"
    local p v
    while read -r p; do
        [ -n "$p" ] || continue
        v="$(_cli_ver "$p")"; warn "  ${p} ($(_shown "${v:-0}"))"
    done < <(type -aP "$bin" 2>/dev/null | awk '!seen[$0]++')
    warn "Remove or upgrade the shadowing copy so '${bin}' resolves ${want}."
    return 0
}

# npm's global installs take sudo only for a prefix the person cannot write
# (NodeSource's /usr; a missing folder judged by the one above). macOS sudo
# keeps $HOME: a sudo npm left root's files in ~/.npm, breaking later installs.
_npm_sudo() {
    [ -n "$SUDO" ] || return 0
    local prefix d
    prefix="$(npm prefix -g 2>/dev/null || true)"
    if [ -z "$prefix" ]; then echo "$SUDO"; return 0; fi
    for d in "$prefix/lib/node_modules" "$prefix/bin"; do
        while [ ! -e "$d" ] && [ -n "$d" ] && [ "$d" != / ]; do d="${d%/*}"; done
        if [ ! -w "${d:-/}" ]; then echo "$SUDO"; return 0; fi
    done
}

# Root's files such a run left are given back (npm's own advice): ~/.npm, and
# the packages and their links in a prefix that is the person's own
# (Homebrew's), which the next CLI upgrade could not replace.
_repair_npm_files() {
    [ "$(id -u)" -ne 0 ] || return 0
    local me prefix="" f
    me="$(id -u)"
    [ -n "$(_npm_sudo)" ] || prefix="$(npm prefix -g 2>/dev/null || true)"
    { if [ -n "$(find "$HOME/.npm" ! -user "$me" -print -quit 2>/dev/null)" ]; then echo "$HOME/.npm"; fi
      [ -z "$prefix" ] || find "$prefix/lib/node_modules" "$prefix/bin" -mindepth 1 -maxdepth 1 ! -user "$me" \
          \( -path "$prefix/lib/*" -o -lname '*node_modules*' \) 2>/dev/null || true
    } | while IFS= read -r f; do
        info "An older installer left $f owned by root. Giving it back to you..."
        $SUDO chown -R -h "$me:$(id -g)" "$f" || warn "Could not give back $f. Run: sudo chown -R $(id -un) \"$f\""
    done
}

# On a Mac, npm's global folder is Homebrew's, which belongs to the account
# that installed it: root never writes there (its files break that account's
# next install). Where the person cannot write it (another account's Homebrew,
# or a folder root owns), they are asked nothing, and the satellite installs
# its own pinned copy for them at its start, in ~/.npm-global
# (satellite/host/cli_versions.py, _npm_install).
_npm_folder_not_yours_on_a_mac() { [ "$OS_TYPE" = "macos" ] && [ -n "$(_npm_sudo)" ]; }

# The CLIs left to the satellite, named for the person ("Claude Code and Codex").
CLIS_LEFT=""

# Install OR upgrade an npm-global CLI to the EXACT pin: a mismatched install is
# upgraded, never skipped, so the copy the proxy spawns from PATH stays in step
# with VERSIONS.md. --allow-scripts lets the CLI's own install step run under
# npm 12, which blocks it (without it `claude` is a stub that exits 1).
_install_pinned_cli() {
    local label="$1" pkg="$2" bin="$3" want="$4"
    local have=""
    if command -v "$bin" &>/dev/null; then
        have="$(_cli_ver "$bin")"
        if [ "$have" = "$want" ]; then
            ok "${label} at pinned ${want}"
            return
        fi
    fi
    if command -v npm &>/dev/null && _npm_folder_not_yours_on_a_mac; then
        CLIS_LEFT="${CLIS_LEFT:+$CLIS_LEFT and }${label% CLI}"
        return 0
    fi
    if command -v "$bin" &>/dev/null; then
        if command -v npm &>/dev/null; then
            info "Upgrading ${label} ${have:-unknown} → ${want}..."
            $(_npm_sudo) npm install -g --allow-scripts="${pkg}" "${pkg}@${want}"
            _verify_resolved_cli "$label" "$bin" "$want"
        else
            warn "${label} is ${have:-unknown}, want ${want}, but npm not present to upgrade."
        fi
    elif command -v npm &>/dev/null; then
        info "Installing ${label} ${want}..."
        $(_npm_sudo) npm install -g --allow-scripts="${pkg}" "${pkg}@${want}"
        _verify_resolved_cli "$label" "$bin" "$want"
    else
        warn "Cannot install ${label}: npm not present."
    fi
}

install_clis() {
    # if-statements, NOT `[ … ] && …` one-liners: under `set -e` a skipped
    # CLI would make the && list (and the function) return 1 and abort the
    # whole installer before the credential helper / summary / --restart.
    if [ "$SKIP_CLAUDE_CLI" != "true" ]; then
        _install_pinned_cli "Claude Code CLI" "@anthropic-ai/claude-code" "claude" "${CLAUDE_CODE_VERSION}"
    fi
    if [ "$SKIP_CODEX_CLI" != "true" ]; then
        _install_pinned_cli "Codex CLI" "@openai/codex" "codex" "${CODEX_VERSION}"
    fi
    if [ -n "${CLIS_LEFT:-}" ]; then
        local copies="copy"
        case "$CLIS_LEFT" in *" and "*) copies="copies" ;; esac
        info "OtoDock installs its own ${copies} of ${CLIS_LEFT} for you when it starts, since this Mac's shared tools are not yours to change."
    fi
}

# ──────────────────────────────────────────────────────────────────────
# Git credential helper for github-mcp (`env_injection` → `git push`)
# ──────────────────────────────────────────────────────────────────────

install_credential_helper() {
    if [ "$SKIP_CREDENTIAL_HELPER" = "true" ]; then
        info "Skipping git credential helper install (SKIP_CREDENTIAL_HELPER=true)"
        return 0
    fi

    if [ ! -f "$CREDENTIAL_HELPER_SRC" ]; then
        warn "Credential helper source not found at: $CREDENTIAL_HELPER_SRC"
        warn "(Expected next to this script. Skipping helper install — git push from"
        warn " sandboxed agents won't auto-use GH_TOKEN until this is set up.)"
        return 0
    fi

    local dst="$CREDENTIAL_HELPER_DST" as="$SUDO" prefix
    if [ "$OS_TYPE" = "macos" ]; then
        # Homebrew's bin (on every PATH a session gets) and brew git's system
        # config, no sudo: a fresh Apple silicon Mac has no /usr/local/bin.
        prefix="$(brew --prefix)"; dst="$prefix/bin/oto-git-credential-helper"; as=""
        # An older run left that config root's: given back in the person's own
        # Homebrew alone. Another account's is theirs (the helper is left out).
        [ ! -e "$prefix/etc/gitconfig" ] || [ -w "$prefix/etc/gitconfig" ] || [ ! -w "$prefix/bin" ] \
            || $SUDO chown "$(id -u):$(id -g)" "$prefix/etc/gitconfig" \
            || warn "$prefix/etc/gitconfig belongs to root. Give it back with: sudo chown $(id -un) $prefix/etc/gitconfig"
    else
        # Only a missing folder: GNU install -d resets an existing one's mode.
        [ -d "${dst%/*}" ] || $SUDO install -d -m 0755 "${dst%/*}"
    fi
    info "Installing git credential helper to $dst..."
    # A Homebrew another account owns: no helper, and the pairing goes on.
    $as install -m 0755 "$CREDENTIAL_HELPER_SRC" "$dst" || {
        warn "Could not install the git credential helper into ${dst%/*}. git push from agents will not use the GitHub account."; return 0; }

    # `git config --system` creates the file and overwrites the key: idempotent.
    info "Wiring the credential helper into git's system config..."
    $as git config --system credential.https://github.com.helper "$dst" \
        || warn "Could not write git's system config. git push from agents will not use the GitHub account."

    ok "Credential helper installed; \`git push\` to github.com now auto-uses GH_TOKEN"
}

# ──────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────

main() {
    info "OtoDock baseline dev tooling installer ($OS_TYPE)"
    info "Sudo prefix: ${SUDO:-<none, running as root>}"

    if [ "$OS_TYPE" = "linux" ]; then
        if [ "$SKIP_TIER_1" != "true" ]; then
            install_linux_tier_1
            install_bun
        fi
        if [ "$SKIP_TIER_2" != "true" ]; then
            install_linux_tier_2
        fi
        install_netns_tools
        install_quota_tools
    elif [ "$OS_TYPE" = "macos" ]; then
        install_macos_all
    fi

    _repair_npm_files
    install_sympy
    install_clis
    install_credential_helper

    echo ""
    ok "Baseline tooling install complete."
    echo ""
    echo "Verify with:"
    echo "    git --version && gh --version && python3 --version && uv --version"
    echo "    node --version && npm --version && pnpm --version"
    echo "    jq --version && rg --version && tree --version"
    echo "    pdftotext -v 2>&1 | head -1 && sqlite3 --version"
    if [ "$SKIP_CREDENTIAL_HELPER" != "true" ]; then
        echo ""
        echo "Credential helper check:"
        echo "    git config --system --get credential.https://github.com.helper"
    fi

    # --- Restart platform services (opt-in) ---
    if [ "$RESTART_PLATFORM" = "true" ] && command -v systemctl &>/dev/null; then
        echo ""
        info "Restarting platform services (--restart given)..."
        for svc in otodock-proxy otodock-phone; do
            if $SUDO systemctl is-enabled "$svc" >/dev/null 2>&1; then
                $SUDO systemctl restart "$svc" && \
                    ok "Restarted $svc" || \
                    warn "Failed to restart $svc — check: systemctl status $svc"
            fi
        done
    # Only a unit that is running needs the restart: dev-setup.sh runs this
    # script with otodock-proxy stopped (it refuses while the unit is
    # active), so keying on is-enabled would call a stopped unit running.
    elif command -v systemctl &>/dev/null && \
         systemctl is-active --quiet otodock-proxy; then
        echo ""
        warn "Platform services are running. Restart them so bwrap remounts pick"
        warn "up new tools and /etc/gitconfig:"
        echo "    sudo systemctl restart otodock-proxy otodock-phone"
        echo ""
        echo "Or re-run this script with --restart to do it automatically."
    fi
}

main "$@"
