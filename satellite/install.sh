#!/bin/bash
# Oto Dock Satellite Installer
#
# This script is a TEMPLATE. The platform's
# `GET /v1/satellite/bootstrap` endpoint generates a self-extracting
# wrapper that defines the variables marked __OTODOCK_*__ below + embeds
# the baseline-tools script and satellite tarball as base64 payloads,
# then concatenates this template at the bottom.
#
# Usage (end-user, via dashboard install command):
#   curl -sL -H "X-Pairing-Token: <token>" \
#     https://<platform>/v1/satellite/bootstrap | bash
#
# Repo-local development invocation (mostly for testing):
#   MACHINE_ID=... MACHINE_SECRET=... PLATFORM_URL=ws://localhost:8400/v1/satellite \
#     SATELLITE_REPO=/path/to/oto-dock bash install.sh

set -euo pipefail

# --- Colors ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info() { echo -e "${BLUE}[INFO]${NC} $1"; }
ok()   { echo -e "${GREEN}[OK]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
err()  { echo -e "${RED}[ERROR]${NC} $1" >&2; }

# --- Required variables ---
# When invoked via the bootstrap endpoint, the wrapper sets these:
MACHINE_ID="${MACHINE_ID:-}"
MACHINE_SECRET="${MACHINE_SECRET:-}"
PLATFORM_URL="${PLATFORM_URL:-}"

# Optional skip-flag (useful when the host is already provisioned).
SKIP_BASELINE_TOOLS="${SKIP_BASELINE_TOOLS:-false}"

# Embedded payloads (base64). The bootstrap endpoint sets these; for
# repo-local invocation they stay empty and we read from $SATELLITE_REPO.
BASELINE_TOOLS_B64="${BASELINE_TOOLS_B64:-}"
CREDENTIAL_HELPER_B64="${CREDENTIAL_HELPER_B64:-}"
SATELLITE_TARBALL_B64="${SATELLITE_TARBALL_B64:-}"
SATELLITE_REPO="${SATELLITE_REPO:-}"

# macOS: the platform's Python minor (PYTHON_VERSION in VERSIONS.md; a test
# holds this default equal to it). The satellite and its MCP environments
# run on it there: Homebrew's plain python3 moves to a new minor before the
# packages the MCPs need publish builds for it.
OTODOCK_PYTHON_MINOR="${OTODOCK_PYTHON_MINOR:-3.13}"

if [ -z "$MACHINE_ID" ] || [ -z "$MACHINE_SECRET" ] || [ -z "$PLATFORM_URL" ]; then
    err "Missing MACHINE_ID, MACHINE_SECRET, or PLATFORM_URL."
    err "This script is meant to be invoked via the platform's bootstrap"
    err "endpoint, which sets these automatically:"
    err ""
    err "  curl -sL -H \"X-Pairing-Token: <token>\" \\"
    err "    https://<platform>/v1/satellite/bootstrap | bash"
    exit 1
fi

# --- Detect OS ---
OS="$(uname -s)"
ARCH="$(uname -m)"
case "$OS" in
    Linux)  OS_TYPE="linux" ;;
    Darwin) OS_TYPE="macos" ;;
    *)      err "Unsupported OS: $OS"; exit 1 ;;
esac
info "Detected OS: $OS_TYPE ($ARCH)"

# --- Prime sudo cache (best-effort). The per-user service model needs NO
# root: the systemd *user* unit is written under $HOME and started with
# `systemctl --user`. Sudo is used ONLY for (1) baseline tools via apt and
# (2) the one-time `loginctl enable-linger` (boot-without-login). Both are
# non-fatal if sudo is unavailable, so we warn rather than exit.
# Skipped entirely when already root or on macOS (brew + launchd need no sudo).
if [ "$OS_TYPE" = "linux" ] && [ "$(id -u)" -ne 0 ]; then
    if command -v sudo &>/dev/null; then
        info "Priming sudo for baseline tools + boot-linger (you may be prompted)..."
        if sudo -v 2>/dev/null; then
            # Keep the sudo timestamp fresh in case the install runs long.
            ( while true; do sudo -n true 2>/dev/null; sleep 60; done ) &
            SUDO_KEEPALIVE_PID=$!
            trap 'kill $SUDO_KEEPALIVE_PID 2>/dev/null || true' EXIT
        else
            warn "sudo declined — baseline tools may not install and boot-linger"
            warn "may need manual setup (sudo loginctl enable-linger $USER). Continuing."
        fi
    else
        warn "sudo not found — assuming baseline tools are pre-installed."
        warn "Set SKIP_BASELINE_TOOLS=true to silence this warning."
    fi
fi

# --- Step 1: baseline tools ---
install_baseline_tools() {
    if [ "$SKIP_BASELINE_TOOLS" = "true" ]; then
        info "Skipping baseline tools (SKIP_BASELINE_TOOLS=true)"
        return 0
    fi

    if [ -n "$BASELINE_TOOLS_B64" ]; then
        info "Running embedded baseline-tools install..."
        # One private temp DIR for both payloads: the baseline script looks
        # for the credential helper NEXT TO ITSELF (repo layout), so the
        # helper must land beside it — and a mktemp dir (0700) also keeps the
        # sudo-copied helper out of reach of /tmp squatting.
        local tmpdir
        tmpdir=$(mktemp -d /tmp/oto-baseline.XXXXXX)
        echo "$BASELINE_TOOLS_B64" | base64 -d > "$tmpdir/install-baseline-tools.sh"
        chmod +x "$tmpdir/install-baseline-tools.sh"
        if [ -n "${CREDENTIAL_HELPER_B64:-}" ]; then
            echo "$CREDENTIAL_HELPER_B64" | base64 -d > "$tmpdir/oto-git-credential-helper"
            chmod +x "$tmpdir/oto-git-credential-helper"
        fi
        bash "$tmpdir/install-baseline-tools.sh"
        rm -rf "$tmpdir"
    elif [ -n "$SATELLITE_REPO" ] && [ -f "$SATELLITE_REPO/scripts/install-baseline-tools.sh" ]; then
        info "Running repo-local baseline-tools install..."
        bash "$SATELLITE_REPO/scripts/install-baseline-tools.sh"
    else
        warn "No baseline-tools payload available — skipping."
        warn "If python/git/node/claude are missing, run scripts/install-baseline-tools.sh."
    fi
}
install_baseline_tools

# --- macOS: Homebrew on this shell's PATH, the login item's names ---
# The baseline ran in a child shell, so its PATH did not come back, and an
# SSH command runs no login shell.
BREW_PREFIX=""
if [ "$OS_TYPE" = "macos" ]; then
    for b in "$(command -v brew 2>/dev/null || true)" /opt/homebrew/bin/brew /usr/local/bin/brew; do
        if [ -n "$b" ] && [ -x "$b" ]; then
            eval "$("$b" shellenv)"
            BREW_PREFIX="$("$b" --prefix)"
            break
        fi
    done
    LAUNCHD_LABEL="com.otodock.satellite"
    PLIST_FILE="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"
    UID_NUM="$(id -u)"
fi

# Stop the login item and wait until launchd lets it go: `bootout` returns
# before the job is gone, and a bootstrap right after it fails. A pairing over
# SSH with nobody at the screen loads it in the user domain when macOS allows that.
macos_stop_job() {
    launchctl bootout "gui/$UID_NUM/$LAUNCHD_LABEL" 2>/dev/null || true
    launchctl bootout "user/$UID_NUM/$LAUNCHD_LABEL" 2>/dev/null || true
    if [ -f "$PLIST_FILE" ]; then
        launchctl unload "$PLIST_FILE" 2>/dev/null || true
    fi
    for _ in $(seq 1 20); do
        launchctl print "gui/$UID_NUM/$LAUNCHD_LABEL" >/dev/null 2>&1 || return 0
        sleep 0.5
    done
    warn "The satellite's login item is still loaded. Continuing."
}

# The login item's PATH: launchd gives it only the system folders, so without
# Homebrew's and the per-user ones no CLI, npm or node resolves.
macos_daemon_path() {
    local d out=""
    for d in ${BREW_PREFIX:+"$BREW_PREFIX/bin" "$BREW_PREFIX/sbin"} /usr/local/bin "$HOME/.local/bin" \
             /usr/bin /bin /usr/sbin /sbin; do
        case ":$out:" in *":$d:"*) ;; *) out="${out:+$out:}$d" ;; esac
    done
    echo "$out"
}

# --- Step 2: Python check ---
PYTHON_CMD=""
if [ "$OS_TYPE" = "macos" ]; then
    # The platform's minor through Homebrew's stable opt path (a patch
    # upgrade of the keg keeps the venv working), else that minor on PATH.
    for cmd in "${BREW_PREFIX:+$BREW_PREFIX/opt/python@$OTODOCK_PYTHON_MINOR/bin/python$OTODOCK_PYTHON_MINOR}" \
               "python$OTODOCK_PYTHON_MINOR"; do
        if [ -n "$cmd" ] && command -v "$cmd" &>/dev/null; then
            PYTHON_CMD="$cmd"
            ok "Python $OTODOCK_PYTHON_MINOR found ($cmd)"
            break
        fi
    done
    # Homebrew's newest python3 is a minor no compiled package serves yet:
    # every Python tool would build from source and fail.
    [ -n "$PYTHON_CMD" ] || warn "Python $OTODOCK_PYTHON_MINOR not found. Install it with 'brew install python@$OTODOCK_PYTHON_MINOR' and pair again, or tools written in Python may not install."
fi
[ -n "$PYTHON_CMD" ] || for cmd in python3 python; do
    if command -v "$cmd" &>/dev/null; then
        version=$("$cmd" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>/dev/null)
        major=$(echo "$version" | cut -d. -f1)
        minor=$(echo "$version" | cut -d. -f2)
        # Floor = PYTHON_MIN_VERSION in VERSIONS.md (3.10; matches the Windows
        # installer) — current LTS distros (Ubuntu 22.04/24.04, Debian 12) ship
        # 3.10–3.12 and must provision. tests/test_python_floor.py pins it.
        if [ "$major" -ge 3 ] && [ "$minor" -ge 10 ]; then
            PYTHON_CMD="$cmd"
            ok "Python $version found ($cmd)"
            break
        fi
    fi
done
if [ -z "$PYTHON_CMD" ]; then
    err "Python 3.10+ required but not found after baseline tools install."
    exit 1
fi

# --- Step 3: directory structure ---
OTO_DIR="$HOME/.oto-dock"
SATELLITE_DIR="$OTO_DIR/satellite"
AGENTS_DIR="$OTO_DIR/agents"
MCPS_DIR="$OTO_DIR/mcps"
info "Creating directory structure at $OTO_DIR..."
mkdir -p "$SATELLITE_DIR" "$AGENTS_DIR" "$MCPS_DIR"
# Owner-only from the start: the tree holds satellite.conf (machine secret),
# logs, and synced agent workspaces — none of it is another local user's
# business, and a default 755 here would leave it all world-readable.
chmod 700 "$OTO_DIR"
ok "Directories created"

# --- Step 4: extract satellite tarball ---
# A Mac paired before runs the satellite from these files: stop it first.
if [ "$OS_TYPE" = "macos" ]; then
    macos_stop_job
fi
if [ -n "$SATELLITE_TARBALL_B64" ]; then
    info "Extracting embedded satellite package..."
    echo "$SATELLITE_TARBALL_B64" | base64 -d | tar -xz -C "$SATELLITE_DIR"
    ok "Satellite package extracted"
elif [ -n "$SATELLITE_REPO" ] && [ -d "$SATELLITE_REPO/satellite" ]; then
    info "Copying satellite package from $SATELLITE_REPO (repo-local install)..."
    cp -r "$SATELLITE_REPO/satellite" "$SATELLITE_DIR/"
    cp "$SATELLITE_REPO/satellite/requirements.txt" "$SATELLITE_DIR/"
    cp "$SATELLITE_REPO/satellite/requirements-exit.txt" "$SATELLITE_DIR/"
    cp "$SATELLITE_REPO/satellite/uninstall.sh" "$SATELLITE_DIR/"
    ok "Satellite package copied"
else
    err "No satellite payload available."
    exit 1
fi

# --- Step 5: venv + Python deps ---
# A Mac paired with Homebrew's newest Python moves to the platform's minor.
# A host without it keeps the venv it has.
if [ "$OS_TYPE" = "macos" ] && [ -d "$SATELLITE_DIR/venv" ]; then
    want="$("$PYTHON_CMD" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
    have="$("$SATELLITE_DIR/venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
    if [ "$want" = "$OTODOCK_PYTHON_MINOR" ] && [ "$have" != "$want" ]; then
        info "Moving the satellite to Python $want (it ran on ${have:-an unreadable Python})..."
        rm -rf "$SATELLITE_DIR/venv"
    fi
fi
if [ ! -d "$SATELLITE_DIR/venv" ]; then
    "$PYTHON_CMD" -m venv "$SATELLITE_DIR/venv"
fi
# pip through the environment's own Python: a script inside the environment
# names, on its first line, the folder the environment was built in, and an
# update builds it in another folder and renames that. The bundled pip
# installs only the files whose SHA-256 the list names. A computer with no
# built file for one of them builds it from its source, which needs Python's
# own build files: the baseline installs the compiler, not those. pip's own
# lines say when a build missed them.
pip_lines="$(mktemp)"
if ! "$SATELLITE_DIR/venv/bin/python" -m pip install -q --require-hashes -r "$SATELLITE_DIR/requirements.txt" 2>&1 \
        | tee "$pip_lines" >&2; then
    if [ "$OS_TYPE" = "linux" ] && grep -q "Python\.h" "$pip_lines"; then
        err "This computer must build some of OtoDock's packages, and it lacks Python's build files. Run sudo apt install python3-dev, then run this command again."
    else
        err "OtoDock's packages did not install. The lines above say why."
    fi
    rm -f "$pip_lines"
    exit 1
fi
rm -f "$pip_lines"
# The credential exit's packages, best effort and from wheels alone: a host
# with no wheel for one of them still installs and runs every tool that
# needs no key; the tools that need one stay off there.
if [ -f "$SATELLITE_DIR/requirements-exit.txt" ]; then
    "$SATELLITE_DIR/venv/bin/python" -m pip install -q --only-binary :all: --require-hashes -r "$SATELLITE_DIR/requirements-exit.txt" \
        || warn "Some packages have no build for this computer. Tools that need a key stay off on it."
fi
ok "Python dependencies installed"

# --- Step 5b: bootstrap uv (needed for MCPs that pin a non-system Python) ---
# Some community MCPs (e.g. unifi-network) declare `python>=3.13` while
# the platform default is 3.13. The satellite's mcp_installer auto-fetches
# the right interpreter via uv. Without uv, those MCPs silently soft-fail
# at install time.
# The baseline step above put a uv on this shell's PATH: the pinned one in
# /usr/local/bin on Linux, brew's on macOS (/opt/homebrew/bin on Apple
# Silicon). That one is used, never replaced by Astral's latest. The daemon
# looks in ~/.local/bin, /usr/local/bin and /usr/bin before its own PATH,
# and launchd gives it no /opt/homebrew/bin, so a uv found only on PATH is
# linked into ~/.local/bin. With none, nothing is fetched: the baseline is
# the one installer of the pinned uv.
uv_on_path="$(command -v uv 2>/dev/null || true)"
if [ -x "${HOME}/.local/bin/uv" ] || [ -x "/usr/local/bin/uv" ] || [ -x "/usr/bin/uv" ]; then
    ok "uv already present"
elif [ -n "$uv_on_path" ]; then
    mkdir -p "${HOME}/.local/bin"
    ln -sf "$uv_on_path" "${HOME}/.local/bin/uv"
    ok "uv found at $uv_on_path (linked into ~/.local/bin for the satellite)"
else
    warn "uv is missing, so tools that need their own Python version will not install here."
fi

# --- Step 6: write satellite.conf ---
# Bare CLI names on purpose: the daemon resolves the actual binary at runtime
# (pin-verified, npm dirs scanned explicitly — host/cli_versions.py), so the
# conf must not freeze whatever this installer shell happens to resolve. A
# capture here once pinned a stale shadowed copy for good.
info "Writing satellite.conf..."
# Create 0600 BEFORE the secret lands in it — a plain redirect would leave a
# umask-default (0644) window between write and the chmod below.
rm -f "$OTO_DIR/satellite.conf"
touch "$OTO_DIR/satellite.conf"
chmod 600 "$OTO_DIR/satellite.conf"
cat > "$OTO_DIR/satellite.conf" <<EOF
[satellite]
machine_id = $MACHINE_ID
machine_secret = $MACHINE_SECRET
platform_url = $PLATFORM_URL
agents_dir = $AGENTS_DIR
mcps_dir = $MCPS_DIR

[cli]
claude_bin = claude

[codex]
codex_bin = codex
EOF
chmod 600 "$OTO_DIR/satellite.conf"
ok "Configuration written"

# --- macOS: the satellite's app ---
# The login item runs OtoDock Satellite.app, so macOS lists the satellite's
# permissions under that name (satellite/host/macos_app.py builds it).
APP_EXE="$OTO_DIR/OtoDock Satellite.app/Contents/MacOS/OtoDock Satellite"

# --- Step 7: install + start per-user service ---
# Per-user model: the daemon runs in the installing user's own session
# (no root, no SYSTEM). A compromise can't reach root; uninstall/restart
# need no elevation. Boot-without-login is handled by `loginctl enable-linger`.
info "Installing per-user service..."
if [ "$OS_TYPE" = "linux" ] && command -v systemctl &>/dev/null; then
    # `systemctl --user` needs a session bus; ensure XDG_RUNTIME_DIR is set
    # (it is in an interactive shell, but be defensive for SSH/non-login).
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    USER_UNIT_DIR="$HOME/.config/systemd/user"
    SERVICE_FILE="$USER_UNIT_DIR/oto-dock-satellite.service"
    mkdir -p "$USER_UNIT_DIR"
    # A user unit always runs as the user (no User=); WantedBy the user's
    # default.target (NOT the system multi-user.target). No After=network
    # (a system target) — the WS client retries until the network is up.
    cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Oto Dock Satellite Daemon

[Service]
Type=simple
ExecStart=$SATELLITE_DIR/venv/bin/python -m satellite
WorkingDirectory=$SATELLITE_DIR
Restart=always
RestartSec=5
# One child the OOM killer ends must not stop every session the unit parents.
# No OOMScoreAdjust below zero and no MemoryMin: a user unit cannot set either
# (measured). The satellite's memory guard keeps this machine's reserve free,
# and every session's process starts at OOM score 500, above the satellite.
OOMPolicy=continue
Environment=HOME=$HOME

[Install]
WantedBy=default.target
EOF
    # Enable linger FIRST. On a headless box with no active login session,
    # `systemctl --user` has no runtime dir / user manager to talk to until
    # linger creates /run/user/<uid> and starts a persistent user manager.
    # (On a normal interactive login the dir already exists; linger is then
    # just what makes the satellite survive logout + start on boot.)
    # Best-effort: try unprivileged first (polkit allows self-linger on many
    # distros), fall back to sudo.
    LINGER_OK=false
    if loginctl enable-linger "$USER" 2>/dev/null \
        || { command -v sudo &>/dev/null && sudo loginctl enable-linger "$USER" 2>/dev/null; }; then
        LINGER_OK=true
    fi
    # Wait (up to ~5s) for the user runtime dir + manager to be reachable —
    # newly-enabled linger starts `user@<uid>.service` asynchronously.
    for _ in $(seq 1 10); do
        [ -d "$XDG_RUNTIME_DIR" ] && systemctl --user >/dev/null 2>&1 && break
        sleep 0.5
    done

    systemctl --user daemon-reload
    systemctl --user enable --now oto-dock-satellite
    ok "systemd user service installed and started (runs as $USER, no root)"

    if [ "$LINGER_OK" = true ] \
        && [ "$(loginctl show-user "$USER" --property=Linger 2>/dev/null)" = "Linger=yes" ]; then
        ok "Boot-linger enabled (starts at boot without login)"
    else
        warn "Could not enable linger. The satellite runs now and after each"
        warn "login, but NOT on a login-less reboot until you run:"
        warn "  sudo loginctl enable-linger $USER"
    fi
elif [ "$OS_TYPE" = "macos" ]; then
    mkdir -p "$HOME/Library/LaunchAgents"
    if "$SATELLITE_DIR/venv/bin/python" "$SATELLITE_DIR/satellite/host/macos_app.py" "$OTO_DIR"; then
        PROGRAM_ARGS="        <string>$APP_EXE</string>"
        ASSOCIATED="    <key>AssociatedBundleIdentifiers</key><string>$LAUNCHD_LABEL</string>"
    else
        PROGRAM_ARGS="        <string>$SATELLITE_DIR/venv/bin/python</string>
        <string>-m</string>
        <string>satellite</string>"
        ASSOCIATED=""
    fi
    cat > "$PLIST_FILE" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LAUNCHD_LABEL</string>
    <key>ProgramArguments</key>
    <array>
$PROGRAM_ARGS
    </array>
$ASSOCIATED
    <key>WorkingDirectory</key><string>$SATELLITE_DIR</string>
    <key>KeepAlive</key><true/>
    <key>RunAtLoad</key><true/>
    <key>StandardOutPath</key><string>$OTO_DIR/satellite.err</string>
    <key>StandardErrorPath</key><string>$OTO_DIR/satellite.err</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>$(macos_daemon_path)</string>
    </dict>
</dict>
</plist>
EOF
    # In the person's desktop session, where the screen is and where macOS
    # asks for permissions, also when the pairing runs over SSH.
    macos_stop_job
    if launchctl print "gui/$UID_NUM" >/dev/null 2>&1; then
        started=false
        for _ in 1 2 3; do
            if said="$(launchctl bootstrap "gui/$UID_NUM" "$PLIST_FILE" 2>&1)"; then
                started=true
                break
            fi
            sleep 2
        done
        if [ "$started" != true ]; then
            err "The satellite's login item did not start. launchctl said: $said"
            err "Try again with: launchctl bootstrap gui/$UID_NUM $PLIST_FILE"
            exit 1
        fi
        ok "launchd service installed and started in your desktop session"
    else
        # Nobody is signed in at this Mac's screen as this person. Where macOS
        # allows it, the login item starts from a remote session, in the
        # background with no screen. macOS 27 refuses (launchctl load exits 134
        # and prints nothing), so the try is quiet. Either way the pairing is
        # complete on disk (satellite.conf holds the machine's secret, the
        # platform keeps a machine that has not come online), and launchd starts
        # the satellite from its plist at the next sign-in.
        if launchctl load "$PLIST_FILE" >/dev/null 2>&1 && launchctl list "$LAUNCHD_LABEL" >/dev/null 2>&1; then
            warn "No one is signed in to this Mac's desktop, so the satellite starts in the background."
            warn "Screen and input control, and the permission questions, need a desktop sign-in."
            ok "launchd service installed and started"
        else
            ok "This Mac comes online the next time you sign in at its screen as $(id -F 2>/dev/null || id -un)."
        fi
    fi
else
    warn "Could not install system service. Run manually:"
    warn "  cd $SATELLITE_DIR && ./venv/bin/python -m satellite"
fi

echo ""
echo -e "${GREEN}Satellite installation complete!${NC}"
echo ""
echo "Machine ID: $MACHINE_ID"
echo ""
if [ "$OS_TYPE" = "linux" ]; then
    echo "Status: systemctl --user status oto-dock-satellite"
    echo "Logs:   journalctl --user -u oto-dock-satellite -f"
elif [ "$OS_TYPE" = "macos" ]; then
    echo "Status: launchctl print gui/$(id -u)/com.otodock.satellite"
    echo "Logs:   tail -f $OTO_DIR/satellite.log"
fi
