"""The satellite package a machine installs: the tarball built from the ``satellite/`` tree
(cached, with its hash), the refusal when the tree is not in this build, and the bootstrap
and install scripts that fetch it."""

import hashlib
import io
import tarfile
from pathlib import Path

from fastapi import HTTPException

from core import host_os
from core.config import deployment

# --- Satellite installer assets ---

# Repo-root path to the `satellite/` package — built from this file's
# location so the proxy works under any deployment layout (dev tree, /opt
# install, container). This file lives at proxy/api/remote/, so the repo root
# (which contains both proxy/ and satellite/) is four parents up.
_SATELLITE_DIR = Path(__file__).resolve().parents[3] / "satellite"


# In-process tarball cache. Built once on first request, refreshed if the
# satellite/ tree is newer. Small (~50 KB) so memory is a non-issue.
# The `sha256` is included so we don't recompute it on every update-push.
_TARBALL_CACHE: dict = {"bytes": b"", "built_at": 0.0, "sha256": ""}


# Top-level files (no `satellite/` prefix) that land alongside the
# package after extraction. The .sh files are used by Linux/macOS
# installs; .ps1 files by Windows; bin/ holds the tray + ARP icon.
# Bundling all in one tarball wastes a few KB but keeps the build code
# simple — each platform only invokes its own. Missing extras are skipped
# (see `if p.exists()` below), so bin/otodock.ico absent in a dev checkout
# is harmless.
_TARBALL_EXTRAS = (
    "requirements.txt", "requirements-exit.txt",  # the second: the credential exit's, best effort on a computer
    "uninstall.sh",       # Linux/macOS
    "uninstall.ps1",      # Windows
    "runner.ps1",         # Windows logon-task entry point + auto-update swap
    "bin/otodock.ico",    # Windows tray + Add/Remove-Programs icon
    "bin/otodock",        # otodock-CLI PATH wrapper (Unix/macOS)
    "bin/otodock.cmd",    # otodock-CLI PATH wrapper (Windows)
    "bin/README.md",      # bin/ notes
)


# Subdirectories under ``satellite/`` that are NOT part of the shipped
# Python package and must never land in the tarball.
_SATELLITE_PKG_SKIP_DIRS = frozenset({"__pycache__", "venv", "tests"})


def _discover_satellite_package_files() -> tuple[str, ...]:
    """Every ``*.py`` under ``satellite/`` (recursively) is part of the package
    tarball. The satellite is a package with subpackages (``transport/``,
    ``sessions/``, ``terminal/``, ``host/``, ``_vendored/``) plus the root
    ``__init__``/``__main__``/``config`` — ALL of them must ship.

    Auto-discovery (rather than a hardcoded allowlist) ensures new modules ship
    with the next auto-update push without anyone having to remember to add them
    to a list — a foot-gun that previously bricked satellites when a new module
    was added without updating the list. **It is also recursive on purpose**:
    an earlier ``iterdir()`` (top-level only) version silently dropped every
    subpackage module the moment the flat layout was split into subpackages,
    bricking satellites with a 3-file tarball whose ``python -m satellite``
    died on ``from .transport... import``. Walk the whole tree.

    Skipped: hidden files/dirs (``.something``), ``__pycache__/``, the satellite
    dev ``venv/``, the ``tests/`` tree (never ships), and ``*_spike.py`` (dev
    exploration scripts). Returns POSIX-relative paths under ``satellite/`` (e.g.
    ``"config.py"``, ``"transport/ws_client.py"``). The trust boundary is who can
    write to this directory in the source tree; the file list is config, not
    security.
    """
    out: list[str] = []
    for p in _SATELLITE_DIR.rglob("*.py"):
        rel = p.relative_to(_SATELLITE_DIR)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if _SATELLITE_PKG_SKIP_DIRS.intersection(rel.parts):
            continue
        if p.stem.endswith("_spike"):
            continue
        if not p.is_file():
            continue
        out.append(rel.as_posix())
    return tuple(sorted(out))


def _build_satellite_tarball() -> bytes:
    """Pack the `satellite/` Python package + cross-platform extras into a
    gzipped tarball ready for the installer to extract.

    Layout after extraction (Linux example, ``-C $SATELLITE_DIR``):
        $SATELLITE_DIR/
            satellite/__init__.py, __main__.py, config.py
            satellite/transport/…, sessions/…, terminal/…, host/…, _vendored/…
            requirements.txt, requirements-exit.txt
            uninstall.sh, uninstall.ps1, runner.ps1
            bin/otodock.ico, bin/README.md

    Package contents are discovered via ``_discover_satellite_package_files``
    (every ``*.py`` under ``satellite/``, recursively, incl. subpackages) —
    adding a new module file to the source tree automatically ships in the next
    push, no allowlist to maintain. Rebuilds when any source file in the tree
    (or any package dir, so adds/removes count) is newer than the cached blob's
    ``built_at``. Threaded callers see consistent bytes — we build locally then
    atomically swap.
    """
    package_files = _discover_satellite_package_files()
    # Find the newest mtime across files we'd include. We also factor in the
    # mtime of the satellite/ dir AND every package subdir, so that adding or
    # removing a module file (which bumps its containing dir's mtime) — even
    # inside a subpackage — invalidates the cache without a proxy restart.
    newest = _SATELLITE_DIR.stat().st_mtime
    _pkg_dirs = {_SATELLITE_DIR} | {
        (_SATELLITE_DIR / name).parent for name in package_files
    }
    for d in _pkg_dirs:
        newest = max(newest, d.stat().st_mtime)
    for name in package_files:
        p = _SATELLITE_DIR / name
        newest = max(newest, p.stat().st_mtime)
    for extra in _TARBALL_EXTRAS:
        p = _SATELLITE_DIR / extra
        if p.exists():
            newest = max(newest, p.stat().st_mtime)

    if _TARBALL_CACHE["bytes"] and newest <= _TARBALL_CACHE["built_at"]:
        return _TARBALL_CACHE["bytes"]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in package_files:
            tar.add(_SATELLITE_DIR / name, arcname=f"satellite/{name}")
        for extra in _TARBALL_EXTRAS:
            p = _SATELLITE_DIR / extra
            if p.exists():
                tar.add(p, arcname=extra)

    data = buf.getvalue()
    _TARBALL_CACHE["bytes"] = data
    _TARBALL_CACHE["built_at"] = newest
    _TARBALL_CACHE["sha256"] = hashlib.sha256(data).hexdigest()
    return data


def get_satellite_tarball_with_hash() -> tuple[bytes, str]:
    """Return (tarball_bytes, sha256_hex). Used by the auth-time auto-update
    push (proxy/ws/satellite.py) — the satellite verifies the hash before
    applying the tarball, so we hash exactly once per rebuild.
    """
    data = _build_satellite_tarball()
    return data, _TARBALL_CACHE["sha256"]


def _require_satellite_source() -> None:
    """Refuse feature entry points when the satellite source tree is not
    part of this build (see ws/satellite.py::satellite_source_available).

    Guards pairing, the bootstrap-installer download, and the update push —
    the operations that need the tree on disk. Management endpoints for
    already-paired machines stay functional so a DB migrated from a full
    build degrades cleanly.
    """
    from ws.satellite import satellite_source_available
    if not satellite_source_available():
        raise HTTPException(
            status_code=404,
            detail="Remote-machine support is not included in this build.",
        )


def _build_bootstrap_script(
    machine_id: str, machine_secret: str, platform_url: str,
    family: str = host_os.LINUX,
) -> bytes:
    """Generate the self-extracting bootstrap script body for a host family.

    Layout (both flavors):
      1. Shebang + env-var exports (MACHINE_ID, MACHINE_SECRET, PLATFORM_URL)
      2. Two base64 payloads: baseline-tools script + satellite tarball
      3. The static install template body (install.sh or install.ps1)

    ``family`` is a word of ``host_os.FAMILIES``; the row's ``powershell``
    fact picks the PowerShell template and header (Windows) over the bash
    ones (Linux and macOS alike — install.sh detects the host with uname).
    """
    import base64 as _b64

    tarball = _build_satellite_tarball()
    tarball_b64 = _b64.b64encode(tarball).decode("ascii")

    scripts_dir = _SATELLITE_DIR.parent / "scripts"
    row = host_os.ROWS[family]

    if row.powershell:
        baseline_path = scripts_dir / "install-baseline-tools.ps1"
        template_path = _SATELLITE_DIR / "install.ps1"
    else:
        baseline_path = scripts_dir / "install-baseline-tools.sh"
        template_path = _SATELLITE_DIR / "install.sh"

    baseline_b64 = (
        _b64.b64encode(baseline_path.read_bytes()).decode("ascii")
        if baseline_path.exists() else ""
    )

    install_template = template_path.read_text()
    # Drop the template's shebang/header — we replace it with our own.
    if install_template.startswith("#!"):
        install_template = install_template.split("\n", 1)[1]

    if row.powershell:
        return _build_powershell_header(
            machine_id, machine_secret, platform_url,
            baseline_b64, tarball_b64,
        ).encode() + install_template.encode()

    # The git credential helper rides as a third payload on Linux/macOS —
    # the baseline script looks for it NEXT TO ITSELF (repo-local layout),
    # so install.sh materializes both into one temp dir; without it every
    # bootstrap install warned "credential helper source not found". A
    # platform session's own git configuration resets this host helper and
    # names the session's credential helper instead.
    helper_path = scripts_dir / "oto-git-credential-helper"
    helper_b64 = (
        _b64.b64encode(helper_path.read_bytes()).decode("ascii")
        if helper_path.exists() else ""
    )

    return _build_bash_header(
        machine_id, machine_secret, platform_url,
        baseline_b64, tarball_b64, helper_b64,
    ).encode() + install_template.encode()


def _cli_pin_env_exports() -> list[tuple[str, str]]:
    """``[(env name, pinned version)]`` for every engine with a CLI, in
    registry order, skipping an empty pin. The env name is the engine's
    ``pin_key`` upper-cased plus ``_VERSION`` — ``CLAUDE_CODE_VERSION`` /
    ``CODEX_VERSION``: the row ``VERSIONS.md`` carries and the name
    ``install-baseline-tools.{sh,ps1}`` read (a contract test pins the
    spelling to the pin key). Read at call time, never frozen at import."""
    from core.session.session_manager import get_all_layers
    out: list[tuple[str, str]] = []
    for layer in get_all_layers().values():
        pin_key = layer.capabilities.runtime.pin_key
        version = layer.pinned_cli_version()
        if pin_key and version:
            out.append((f"{pin_key.upper()}_VERSION", version))
    return out


def _build_bash_header(
    machine_id: str, machine_secret: str, platform_url: str,
    baseline_b64: str, tarball_b64: str, helper_b64: str = "",
) -> str:
    def _esc(v: str) -> str:
        return v.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")

    # CLI pins ride along (exported — the baseline script runs as a CHILD
    # bash, unlike the payload vars below) so pairing-time installs use THIS
    # proxy's pinned versions rather than the script's baked defaults. Tiny
    # values, so MAX_ARG_STRLEN is no concern; empty pins are skipped — the
    # baseline script's ${VAR:-default} treats empty as unset.
    pin_exports = "".join(
        f'export {name}="{_esc(version)}"\n' for name, version in _cli_pin_env_exports()
    )
    return (
        "#!/bin/bash\n"
        "# Auto-generated by /v1/satellite/bootstrap. Do not edit.\n"
        "set -euo pipefail\n"
        "\n"
        f'export MACHINE_ID="{_esc(machine_id)}"\n'
        f'export MACHINE_SECRET="{_esc(machine_secret)}"\n'
        f'export PLATFORM_URL="{_esc(platform_url)}"\n'
        + pin_exports +
        # A paired machine runs no agent sandbox, so no pasta: the baseline
        # script keeps the host's passt or takes the distro's, never spends
        # the pairing compiling the pinned one. A value set beforehand stays.
        'export OTODOCK_PASST_BUILD="${OTODOCK_PASST_BUILD:-distro}"\n'
        "\n"
        # The two base64 payloads are PLAIN (unexported) shell variables, not
        # `export`ed. The Linux kernel caps any single ENVIRONMENT string at
        # MAX_ARG_STRLEN (128 KiB = 32 × page); the satellite tarball base64 is
        # ~140 KiB. Exporting it makes the FIRST external command install.sh
        # runs (`uname`) die with "Argument list too long" — execve must copy
        # the oversized env into the child. A plain assignment lives only in
        # this bash process (the whole bootstrap runs in one `bash <(...)`
        # process) and the install.sh body reads it via `${VAR:-}` in that same
        # process, so export was never needed. Windows dodges the same limit
        # via PowerShell script variables (see _build_powershell_header).
        "# Embedded payloads (base64). Read by install.sh below (same process).\n"
        f'BASELINE_TOOLS_B64="{baseline_b64}"\n'
        f'CREDENTIAL_HELPER_B64="{helper_b64}"\n'
        f'SATELLITE_TARBALL_B64="{tarball_b64}"\n'
        "\n"
        "# --- install.sh template body ---\n"
    )


def _build_install_commands(
    public_host: str, pairing_token: str,
) -> dict[str, str]:
    """Build the per-OS install commands shown in the pairing modal.

    Returns ``{linux, macos, windows}``. linux and macos use the same
    bash bootstrap (install.sh auto-detects via uname); windows uses
    PowerShell with execution-policy bypass scoped to the invocation.

    ``bash <(curl ...)`` (process substitution) keeps the script's stdin
    connected to the terminal — essential for ``sudo -v`` prompts inside
    install.sh. Windows saves the bootstrap to a file and runs the file.
    """
    bootstrap_url = deployment.bootstrap_url(public_host)
    bash_cmd = (
        f'bash <(curl -sL -H "X-Pairing-Token: {pairing_token}" '
        f'"{bootstrap_url}?os=linux")'
    )
    # Windows command: PowerShell. -ExecutionPolicy Bypass is scoped to
    # this invocation only. Runs in a NORMAL (non-admin) PowerShell — the
    # per-user install registers a logon Scheduled Task, no service/HKLM.
    #
    # The bootstrap is saved to a file and run as a file, never `iex`'d:
    # Windows' antimalware scan (AMSI) reads every command line before it
    # runs and refuses the download-and-run shape (`iex (iwr ...).Content`)
    # as a download cradle, whatever the fetched script holds. The script
    # itself is scanned when the file runs, as it always was.
    #
    # No `$` anywhere: when the user pastes the one-liner into PowerShell,
    # the OUTER shell would expand a variable to empty before the inner
    # shell sees it. The temp folder is read from .NET instead, twice.
    ps_script = "(Join-Path ([IO.Path]::GetTempPath()) 'otodock-pair.ps1')"
    ps_inner = (
        f"iwr -Headers @{{'X-Pairing-Token'='{pairing_token}'}} "
        f"'{bootstrap_url}?os=windows' -OutFile {ps_script}; & {ps_script}"
    )
    windows_cmd = (
        f'powershell -ExecutionPolicy Bypass -Command "& {{ {ps_inner} }}"'
    )
    return {
        host_os.BOOTSTRAP_LINUX: bash_cmd,
        host_os.BOOTSTRAP_MACOS: bash_cmd,
        host_os.BOOTSTRAP_WINDOWS: windows_cmd,
    }


def _build_powershell_header(
    machine_id: str, machine_secret: str, platform_url: str,
    baseline_b64: str, tarball_b64: str,
) -> str:
    # PowerShell single-quoted strings are LITERAL — no interpolation,
    # no escapes except '' for a single quote. So we only need to
    # escape single quotes within the values.
    #
    # IMPORTANT: large payloads (tarball, baseline) go into PowerShell
    # *script variables*, NOT $env:* — Windows enforces a 32,767-char
    # per-environment-variable limit, and our tarball is ~480 KB base64.
    # Script vars (the bootstrap runs as one script file, so vars set in
    # this header are visible to install.ps1 below) are RAM-bound with no
    # such limit.
    def _esc(v: str) -> str:
        return v.replace("'", "''")

    # CLI pins ride along ($env: — visible to install-baseline-tools.ps1) so
    # pairing-time installs use THIS proxy's pinned versions rather than the
    # script's baked defaults. Only set when non-empty: the .ps1 default falls
    # back on falsy $env: values.
    pin_lines = "".join(
        f"$env:{name} = '{_esc(version)}'\n" for name, version in _cli_pin_env_exports()
    )
    return (
        "# Auto-generated by /v1/satellite/bootstrap?os=windows.\n"
        "# Do not edit -- runs as a saved script in a normal (non-admin) PowerShell.\n"
        "Set-StrictMode -Version Latest\n"
        "$ErrorActionPreference = 'Stop'\n"
        "\n"
        # Small identifiers — $env: is fine and convenient (visible to
        # subprocess inheritance, etc.).
        f"$env:MACHINE_ID = '{_esc(machine_id)}'\n"
        f"$env:MACHINE_SECRET = '{_esc(machine_secret)}'\n"
        f"$env:PLATFORM_URL = '{_esc(platform_url)}'\n"
        + pin_lines +
        "\n"
        # Large payloads — script variables, NOT $env:*. install.ps1
        # reads `$BASELINE_TOOLS_B64` / `$SATELLITE_TARBALL_B64` from
        # the parent scope (the same script file).\n"
        f"$BASELINE_TOOLS_B64 = '{baseline_b64}'\n"
        f"$SATELLITE_TARBALL_B64 = '{tarball_b64}'\n"
        "\n"
        "# --- install.ps1 template body ---\n"
    )
