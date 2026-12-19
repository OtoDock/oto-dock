# OtoDock Versions

This file is the **single source of truth** for all runtime versions used by the platform. Bump a version here first. These read this file: the image build and CI (through `scripts/versions.sh`), `scripts/dev-setup.sh`, the release workflow and the proxy (`/health`, the CLI pins). Some defaults cannot read it: the installers', the Dockerfile `ARG`s, the compose literals and CI's Postgres images. They are mirrored by hand and held equal by the mirror tests ("Update procedure" step 3).

> Status: The **CLI pins** (`CLAUDE_CODE_VERSION` / `CODEX_VERSION`) are wired end-to-end: install scripts + a runtime parser in `proxy/config_paths.py` → fleet reconcile. See "CLI pin-and-freeze" below. The **base-image pins** (`PYTHON_IMAGE` / `NODE_IMAGE` / `POSTGRES_IMAGE` / `OTODOCK_VERSION`) are wired into the Docker build by `scripts/versions.sh`, a shell parser mirroring `config_paths.py::_read_pinned_version`. It feeds the `build.args` of `docker-compose.build.yml` (the build overlay), via the `scripts/compose.sh` wrapper. Bumping a version here rebuilds on the new base with no Dockerfile edit. The Dockerfile `ARG` defaults are the fallback for a bare `docker compose` build.

---

## Platform version

```
OTODOCK_VERSION=2.1.0
```

The platform's own version. Bumped on every minor/major release. Released versions follow semver (`v1.0.0`, `v1.0.1`, `v1.0.2`).

`-dev` suffix indicates work in progress between releases. Stripped on release.

The Android app takes its version from this line. `versionName` is the value
as written. `versionCode` is (major × 10000 + minor × 100 + patch) × 100 +
`OTODOCK_ANDROID_BUILD`, 0 to 99. A change here runs the Android build check.

The iOS app reads the same line (`dashboard/ios/App/version.sh`, a build
phase). `CFBundleShortVersionString` is the value without a `-dev` suffix.
`CFBundleVersion` is the same sum with `OTODOCK_IOS_BUILD`, 0 to 99, as the
last two digits. Raise it only to upload the same version to TestFlight again.

Capacitor has no row in this file: `dashboard/package-lock.json` pins it.
`pdfjs-dist` has no row either: `dashboard/package.json` pins it exactly. A
bump reads its security notices and the data list in `viewerEngineFiles.test.ts`.

## Docker base images

```
POSTGRES_IMAGE=postgres:16.16-alpine@sha256:81e77a4833487b8132fe4b00bedd39dc3f74b8641e387f19312a48f7de218c2e
PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90
NODE_IMAGE=node:26.13.1-trixie-slim@sha256:e6bedef217677b276c591795e169840edd9096dbf13f29df8ef8d1856b8820bc
```

Pinned to the exact version AND the digest of its manifest list (`<image>:<tag>@sha256:<digest>`). That is the digest Docker Hub serves for the tag and `docker buildx imagetools inspect <image>:<tag>` prints. A build resolves exactly these bytes on either architecture. A tag the upstream rebuilds under the same name (a patched base) changes nothing until the digest is bumped on purpose. The versions sweep compares each digest with the one the tag serves today and reports DIGEST when the tag moved. The tag part is compared with upstream.

## Published image architectures

| Image | linux/amd64 | linux/arm64 |
|-------|-------------|-------------|
| `otodock-proxy` | yes | yes |
| `otodock-file-tools` | yes | yes |
| `otodock-phone` | yes | yes |
| `otodock-render` | yes | yes |

The release tags are manifest lists, so `docker pull` resolves per host and no
Compose change is needed on either architecture. The release workflow fails
when a tag's list lacks either one, and the release tooling verifies the pull
of both before the release counts. The source flow (`scripts/compose.sh up -d
--build`) builds the host's own architecture. Every Python dependency of the
three images installs from a wheel on both. The Silero VAD model is vendored
and runs on onnxruntime, see the compatibility-locked table below.

## Runtime binary versions

These are what the platform installer installs on the host machine. Every install path that provisions a host runs `scripts/install-baseline-tools.{sh,ps1}`.

- **uv and pnpm** are installed when absent and upgraded when the host's copy is older than the pin. A newer one is left alone, and on macOS brew's current ones are taken.
- **uv on Linux** is judged by `/usr/local/bin/uv`, the copy the agents' sandboxes run. Else it is judged by the `uv` on `PATH`, which is copied into `/usr/local/bin` when it is at or above the pin. An install runs `pipx install --force` for the installing user. That replaces whatever sits at `~/.local/bin/uv`, a pipx-managed copy or a standalone one. A copy elsewhere on `PATH` stays and wins wherever it comes first. `/usr/local/bin/uv` ends at or above the pin.
- **Node** is installed when absent. The check is `npm` on Linux, where the NodeSource major floats within it, and `node` on Windows, winget's current LTS. macOS takes brew's current `node` (`brew install` also upgrades an outdated one).
- **Bun** (Linux) and the two CLIs are installed or moved to the exact pin.
- **sympy** is installed when `python3` cannot import it (the `.ps1` re-pins it on every run).

```
NODE_VERSION=26.13.1
PYTHON_VERSION=3.13.18
PYTHON_MIN_VERSION=3.10
UV_VERSION=0.13.7
NPM_VERSION=11.20.0
PNPM_VERSION=12.16.1
SYMPY_VERSION=1.14.0
CLAUDE_CODE_VERSION=2.1.346
CODEX_VERSION=0.177.4
GH_VERSION=2.103.3
BUBBLEWRAP_VERSION=0.6.1
BUBBLEWRAP_MIN_VERSION=0.6.0
PASST_VERSION=2026_10_02.cba3570
PASST_MIN_VERSION=2023_12_30
BUN_VERSION=1.4.4
BUN_SHA256_LINUX_X64=1.4.4:bf8ccbfb2b0b80159e0f9a6d15c55317add8077534dbc6130a3edb52fccb395c
BUN_SHA256_LINUX_X64_BASELINE=1.4.4:e0446eb55995772eb9894bebae9a6be368d985a8b9271ee124486f9946eedd76
BUN_SHA256_LINUX_AARCH64=1.4.4:baa6bb36f51d6e58561e02bbea825038a9df454f673d6d776e8bbf86f8c7850e
UV_SHA256_WINDOWS_X86_64=0.13.7:0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021
UV_SHA256_WINDOWS_AARCH64=0.13.7:505d9e65e7692bac3ddf98c66754aa26c5050c409c184af30a881a0a72cc85e3
PIPX_VERSION=1.17.12
HOMEBREW_INSTALL_COMMIT=f51df25fab7edc69fc5912cca126462bb64a6b9c
HOMEBREW_INSTALL_SHA256=f51df25fab7edc69fc5912cca126462bb64a6b9c:34090c61925f5d5c4caca7f1f7089efac33056b1603b4d62b4671d8d22f28fb3
```

Notes:
- **Python**: two pins.
  - `PYTHON_VERSION` (3.13.18) is the platform's own interpreter. It serves the proxy, phone and file-tools images (`python:3.13.18-slim-trixie`, Debian 13, exact), the uv-managed dev venvs, and CI by its minor (`python-version: '3.13'`, the runner's newest 3.13 patch).
  - `PYTHON_MIN_VERSION` (3.10) is the **host floor**. The satellite venv and the baseline tooling run on the host's own `python3`. Ubuntu 22.04 ships 3.10, Debian 12 3.11, Ubuntu 24.04 3.12. On Windows the installer provisions Python 3.12 via winget when no real interpreter at or above the floor is present. On macOS the installers take the platform's minor, Homebrew's `python@3.13` through its stable opt path. They use it for the satellite and every MCP venv it makes, since brew's plain `python` moves to a minor no compiled package serves yet.
  - The satellite is written to 3.10: no newer feature, and `tomllib` is guarded. Its lockfile is compiled at the floor. CI runs its suite on the floor and on the platform's Python. `satellite/tests/test_python_floor.py` pins every site that states the floor.
  - Auto-update never changes a host's interpreter, so raising the floor is a fleet compatibility event. Every paired machine below the new floor needs a newer Python, and a re-pair, before the satellite release that uses it.
- **Node**: minimum is 22 LTS. We default to 26.13.1, the 26 line ("Lithium"), Active LTS since 2026-10-28 (24 "Krypton" is in maintenance since 2026-10-20). `NODE_IMAGE` names the `-trixie-slim` tag. That is the same Debian release as the Python base the image's node stage hands the binary to (Node's binaries need glibc 2.28 or later). A native install moves to the pinned major when `scripts/dev-setup.sh` runs. The installer adds Node only where `npm` is absent, so a paired machine keeps its own. Capacitor 8 requires Node 22+. `NPM_VERSION` is the npm that `NODE_VERSION` bundles (11.20.0 with 26.13.1, per the `npm` field of nodejs.org's dist index). Nothing installs npm by version, and the image's npm comes from `NODE_IMAGE`. The installers and the satellite allow the CLI package's own install scripts (`--allow-scripts`), which npm 12 blocks by default.
- **pnpm**: installed via `npm install -g --allow-scripts=pnpm pnpm@${PNPM_VERSION}` by the installer, which also upgrades an older copy to the pin. It is a faster Node package manager for some MCP authors / agent workflows. The pinned major is 12, the Rust rewrite. Its npm package carries the native binary in a per-platform optional dependency, and its install step puts it at the bin path. npm 12 skips install steps by default and leaves a shim that runs the binary through Node, hence the flag. pnpm 12:
  - Adds the `pn` and `pnx` command names.
  - Keeps the lockfile format. An existing project's first install may rewrite its lockfile once.
  - Fetches GitHub git dependencies over HTTPS.
  - Refuses `--frozen-lockfile false`.
  - Needs its metadata cache for an `--offline` install even with a lockfile. pnpm 11 went on without it.

  In a local agent's sandbox the store sits at the mount's root (`/workspace/.pnpm-store`, as with 11). Its metadata cache sits beside the store: the sandbox sets `PNPM_CONFIG_CACHE_DIR` to the scope's `.cache/pnpm`, since pnpm 12 refuses an offline install without it.
- **sympy**: symbolic maths in the agents' python (the file-tools maths workflow). The baseline installers install it pip-first into whatever `python3` resolves to (exact pin). Externally-managed system pythons (PEP 668) fall back to the distro package (`python3-sympy`), whose version floats with the distro. Presence beats an exact pin there. On macOS the exact pin goes into the user site of brew's `python3` (`--user --break-system-packages`, no sudo). Brew has no sympy formula. The Windows installer runs `pip install --user sympy==<pin>` on the real Python on every run (no distro fallback).
- **Claude Code**: 2.1.346 (2026-12-11, reviewed from 2.1.325). The pin follows npm's `latest` tag. From 2.1.339 the binary is compiled: it needs a stack of 540 KB or more and may not start under `vm.overcommit_memory=2`, a low `ulimit -d` or as x64 under Rosetta. Fable 5.2 needs ≥2.1.321, Opus 5.5 ≥2.1.280, Sonnet 5.5 ≥2.1.284 and Haiku 5.5 ≥2.1.296: an older CLI prints `[claude-code:unrecognized_model]` or runs the model with a 200K compaction window.
- **Codex**: 0.177.4 (2026-12-12, reviewed from 0.170.0). GPT-6.2 Sol, the default, needs 0.169.1. GPT-6.3 Astra needs 0.177.3 (0.170.0 refuses it on a ChatGPT sign-in) and runs when a start names no model: every run names one. GPT-6.1 Terra needs 0.166.0. From 0.168 a resume keeps a thread's saved provider, so a session whose provider changed starts fresh.
- **GitHub CLI**: `GH_VERSION` is a reference value only: the installer adds the cli.github.com apt repo and installs the **latest** `gh` (no pin). It also names the gh whose help `proxy/auth/gh_flags.py` was read from. An agent's GitHub reach reads gh commands by that table, so a newer gh's new flag stops a narrowed agent's command until the table is read again with `scripts/gen-gh-flags.py`.
- **Bubblewrap**: distro-provided (`apt install bubblewrap`), **not** pinned to an exact version. `BUBBLEWRAP_VERSION` is an informational reference: Ubuntu 22.04 LTS ships 0.6.1, Debian 12 ships ~0.8, and Debian 13, the proxy image's base, ships 0.12.0. `BUBBLEWRAP_MIN_VERSION` (0.6.0) is the **documented floor**: the realistic oldest supported host (Ubuntu 22.04 LTS ships 0.6.1) for the namespace/seccomp/mount features the sandbox uses. It is documentation, *not* a runtime gate (no `bwrap --version` preflight). Don't raise it higher (0.8+ would exclude Ubuntu 22.04 LTS, still supported to 2027).
- **passt / pasta**: provides the user-mode network stack that wraps **every** agent sandbox in an isolated network namespace (always on, there is no toggle). Date-versioned upstream (`YYYY_MM_DD.<short-sha>`).
  - `PASST_VERSION` is the release the installer BUILDS from its git tag (`https://passt.top/passt`). The clone is refused unless it is the tag's commit, `cba357068dc586e7540971eb40bb56c5e62c4de1` for the pin. The installer builds wherever the host offers nothing at or above the floor (Debian 12 and Ubuntu 22.04 hosts), and always in the proxy image. Debian 13's own passt meets the floor, but the Dockerfile sets `OTODOCK_PASST_BUILD=required`, so the image builds the pin or fails rather than ship another.
  - passt.top keeps no versioned static build and none for aarch64, which is why it is a source build. gcc, make and git are baseline tools. The build is `make passt`, plus `passt.avx2` on x86_64, which passt execs on a CPU with AVX2 and installs beside it (1.9.1). The licence texts, the source it was built from (`passt-<version>.tar.gz`, about 400 KB, GPL-2.0-or-later) and a note naming the commit land in `/usr/local/share/doc/passt`.
  - `PASST_MIN_VERSION` is a *feature* floor (the build must support `--no-map-gw` + per-port `-T` forwarding), not a staleness pin. A pasta at or above it stays, and a distro passt at or above it is installed as is (Ubuntu 24.04, Debian 13).
  - The compute machine's check at its start refuses to run sessions if `pasta`, `ip` or `bwrap` is missing or namespaces are blocked. It notes (never refuses) a pasta older than the floor. Such a pasta still runs the launcher, and every 1.8.x image shipped one.
  - Outside the image a failed build keeps the host's own pasta, else takes the distro's passt, never upstream's moving build. `OTODOCK_PASST_BUILD=distro`, which a paired machine's bootstrap sets, never builds or downloads: with no pasta and no distro passt it warns and goes on.
  - The versions sweep compares the pin with the newest upstream tag. Bump it with the commit in the installer (`passt_commit`), then an image build and `scripts/image-boot-check.sh`, which runs the agent shape (pasta wrapping bwrap) in the built image.
- **Bun**: the runtime of app servers (apps with a `server/` folder). The machine that runs the app (the compute machine or a paired computer) starts its server in its sandbox with Bun mounted. PINNED exactly (`BUN_VERSION`). Releases are tagged `bun-v<version>`. `scripts/install-baseline-tools.sh` installs the release for the host (`bun-linux-x64`, `-aarch64`, `-baseline` without AVX2) as `/usr/local/bin/bun`, in the image too. A bump is the pin, its three SHA-256 rows and their defaults in `install_bun`, which the Docker build uses before this file is in. Then a fresh `bun --version` and a deploy of an app with a server.
- **Checked downloads**: a `*_SHA256_*` row is `<version>:<sha256>` of a file an installer fetches and runs (Bun's zips, uv's Windows zips, Homebrew's installer). A file that differs is not installed, and the image's build stops. `PIPX_VERSION` (Windows) is the newest pipx for the host floor.

## Deliberate pins: DO NOT bump (compatibility-locked)

These are pinned for correctness, not staleness. A "selective reconcile" /
"bump everything to latest" pass MUST skip them: bumping any one breaks a
runtime path. Each pin documents its reason at the pin site.

| Pin | Where | Why it's locked |
|-----|-------|-----------------|
| `camoufox==0.5.8` + `playwright==1.62.0` + `@playwright/mcp@0.0.78` | the community catalog's `camoufox/Dockerfile` (`ARG`s) | `@playwright/mcp`'s MCP code lives in the nightly playwright-core it bundles (`1.62.0-alpha-…`), and camoufox caps Playwright (below 1.63 for 0.5.8). The Dockerfile **overwrites** camoufox's driver `playwright-core` with the MCP's bundled alpha core so both ends speak the same connect protocol. The three move together. The catalog's weekly upstream report computes the newest set that fits. |
| `cartesia>=3.2,<4.0` (lock 3.2.0) | `audio/pyproject.toml`, `phone/requirements.txt` | Cartesia 3.x exposes the public context/push API with a dict `output_format`. The old private `cartesia._types.OutputFormat` import (≤2.x) is gone, and 4.x is a future break. The audio TTS provider is written against 3.x. |
| `audio/models/silero_vad.onnx` (Silero VAD v5.1.2, vendored) | `audio/models/README.md` | Not a package pin but a locked file: VAD behaviour is runtime semantics (the phone's endpointing tuning depends on these exact weights and on the one feed built in `audio/providers/vad/silero_model.py`). Swapping the model file is a tuning change. Prove equivalence against the previous file, or re-tune, before shipping. |
| `audio/models/lang-id-ecapa-voxlingua107.onnx` (SpeechBrain ECAPA VoxLingua107, INT8 ONNX, vendored) | `audio/models/README.md` | A locked file, not a package pin. The language rule's thresholds (`audio/providers/lid/rule.py`: LEAN, SURE, the prior, the voice floors) were set by a benchmark against these exact weights and this quantization. The benchmark was 482 clips, six languages, 16 kHz and an 8 kHz line. A re-export or another model is a tuning change: re-run the benchmark's rule rows and re-set the thresholds before shipping it. The export recipe is in the README. |
| Base images: `postgres:16.16-alpine`, `python:3.13.18-slim-trixie`, `node:26.13.1-trixie-slim`, each with its manifest-list digest | (this file) | Exact for reproducible image builds. Bump the tag or the digest deliberately, not opportunistically. |

> **Per-MCP SDK version spread is expected, not drift.** Each MCP has its own
> venv (`mcps/{cat}/{name}/venv/`), so different `mcp` / `uvicorn` / `starlette`
> versions across MCPs are isolated by design. Don't "unify" them: pin each to
> a *validated* version (the one its venv actually runs) and leave it.

## Distro-default dev tools

The installers `apt install` the following tools at whatever version the
host's package index provides. That is `scripts/install-baseline-tools.sh`,
run by the platform install and every consumer that provisions a host. No
version pinning is needed, because the CLI surface is stable across years:

```
git jq ripgrep tree make gcc build-essential
poppler-utils sqlite3
```

These are baseline "every agent sandbox should have these" tools. See
`scripts/install-baseline-tools.sh` for the canonical
apt-install block. If a specific tool needs version-pinning later
(release introduces a flag break), promote it into the pinned table
above and document the reason.

## Proxy-side media tooling (NOT agent-facing)

```
ffmpeg ffprobe   # proxy-side only; any recent build (≥4.x); no pin needed
```

`ffmpeg` + `ffprobe` are installed for the **proxy process only**, to transcode
non-web-native audio/video (e.g. iPhone HEVC `.mov`) into browser-playable MP4
for inline playback in chat + workspace (`proxy/services/media/media_pipeline.py`).

**Unlike the distro-default tools above, these must NOT be reachable by agent
sandboxes or installed on satellites.** They are deliberately excluded from
`scripts/install-baseline-tools.sh` (which is mounted into the bwrap sandbox).
Install them to a path OUTSIDE the sandbox-mounted system dirs
(`/usr`,`/bin`,`/lib`,`/sbin`), e.g. `/opt/otodock/bin/`. Point the proxy
at them via `OTO_FFMPEG_PATH` / `OTO_FFPROBE_PATH` (see `config.env.example`).
The proxy falls back to a `PATH` lookup when those are unset (dev convenience).
No version pin: the CLI surface is stable across years, and any recent ffmpeg
works. (A future `video-mcp` will use its own Dockerized ffmpeg for agent-driven
editing/transcription, unrelated to this playback path.)

## CLI pin-and-freeze

The platform runs against **exact** Claude Code / Codex CLI versions. `CLAUDE_CODE_VERSION` / `CODEX_VERSION` above are the single source of truth. Everything reads them, so a one-line bump here propagates fleet-wide.

**Source → consumers**
- `scripts/install-baseline-tools.sh` (Linux/macOS) and `scripts/install-baseline-tools.ps1` (Windows) both **install-or-upgrade** the global npm package to the pin (mismatch → upgrade, not skip). They pass `--allow-scripts=<package>`, so npm 12, which blocks install scripts by default, still runs the CLI's own install step. Claude Code's puts its native binary in place, and npm 11 and 10 run it anyway. The `.sh`/`.ps1` defaults mirror the values above and are what every Docker image installs (`proxy/tests/execution/test_engine_descriptor.py::test_the_installer_defaults_mirror_the_pins` holds them equal). Override per-run via the `CLAUDE_CODE_VERSION` / `CODEX_VERSION` env vars.
- `proxy/config_paths.py` parses these out of this file at startup → `PINNED_CLAUDE_CODE_VERSION` / `PINNED_CODEX_VERSION` (missing/garbled → "" → reconcile becomes a no-op, never a crash).

**Propagation + reconcile (the freeze)**
- The proxy ships the pins to each satellite in the WS `auth_result` (`cli_pins`). The satellite records them synchronously at auth (`cli_versions.set_pins`), before any spawn command can arrive. It runs `reconcile_cli_versions()` off-thread (fail-open), **verify-first**:
  - It scans candidate binaries: the `satellite.conf` hint, the service PATH and npm's global bin dirs. It probes `--version` against the pin.
  - A candidate already at the pin is recorded with NO install. `npm i -g --allow-scripts=<pkg> <pkg>@<pin>` runs only when nothing satisfies the pin.
  - A binary that prints no version, npm 12's stub `claude`, satisfies nothing.

  Every session spawn then resolves through the recorded pin-verified path (`resolve_spawn_bin*`, with a spawn-time fast-verify for the first session racing a cold install). So PATH order and stale `satellite.conf` absolutes can never pick a shadowing install (e.g. a native-installer copy in `~/.local/bin`). With no pin shipped, the conf hint keeps full authority. On sudo-less Linux the global npm prefix (NodeSource `/usr`) isn't writable. The install falls back to `--prefix ~/.npm-global`, whose `bin/` the satellite prepends to PATH at startup (`ensure_user_npm_bin_on_path`). A Mac on another account's Homebrew falls back too. Satellites also report the resolved per-CLI `{version, path}` after every reconcile pass (`cli_status`). The admin Remote Machines cards show it, with an amber highlight when a machine drifts from the pin. Design doc: `satellite/host/cli_versions.py` module docstring.
- The CLIs' **own** auto-update is disabled so they can't drift: Claude Code via `autoUpdates: false` in `settings.json` (`core/layers/cli/config_dir.py`) **+** `DISABLE_AUTOUPDATER=1` env (`core/sandbox/env_builder.py`). Codex has **no silent auto-updater** (only the manual `codex update` subcommand), so nothing is added there: the npm pin is its freeze.
  - Satellites apply the same freeze on their side (`satellite/sessions/cli_session.py` writes `autoUpdates: false`, and the satellite env carries `DISABLE_AUTOUPDATER=1`).
- The install's own compute machine reconciles its CLIs to the pins at its sign-in, like every machine (`satellite/host/cli_versions.py`). The proxy checks no CLI itself.

**To bump a CLI version:**

1. Edit `CLAUDE_CODE_VERSION` / `CODEX_VERSION` above.
2. Update the matching defaults in `scripts/install-baseline-tools.{sh,ps1}` and the review notes in the execution-layers docs.
3. Run the installer on the proxy host or build the new image first (a machine reconciles at its sign-in).
4. Restart the proxy (re-reads the pin) → satellites self-reconcile on reconnect.

The row's name is the engine's `pin_key` upper-cased plus `_VERSION`. The bootstrap headers and `/health` read the registry.

- **Codex bumps require:**
  - **A live app-server smoke test.** Its turn/thread surface is only re-verified by hand.
  - **A probe of the approval policies over RPC.** Every app-server thread sends `on-request`, or `never` under `danger-full-access`, with `approvalsReviewer` `user`, or `auto_review` in Auto (`codex_approvals.approval_policy` / `approvals_reviewer`).
  - **A re-read of the hooks crate**: the 14 events, the Stop output shape and whether the Stop input grows a `background_tasks` list, and `bypass_hook_trust`.
  - **A refresh of the local-model catalog's instructions text.** `proxy/core/layers/codex/codex_base_instructions.md` must equal `codex-rs/models-manager/prompt.md` at the new tag (`https://raw.githubusercontent.com/openai/codex/rust-v<pin>/codex-rs/models-manager/prompt.md`). Update the length/hash constants in `proxy/tests/session/test_codex_local_model_catalog.py` and the tag in `codex_base_instructions.NOTICE`.
- **CLI bumps: run `proxy/tests/session/test_typed_sign_out.py` on the new pin, none skipped.** A sign-out ends one sign-in.
- **Claude bumps: re-check the TUI diff colors** against `dashboard/src/lib/terminal/ptyBrandColors.ts`, whose exact truecolor triples the dashboard terminal rewrites (a change degrades silently to the stock colors). The binary is compiled: each of the file's 14 values must be a string in it (`grep -c -a -F 'rgb(105,219,124)'`, the greys spelled `rgb(240, 240, 240)`), and a terminal edit shows the tint.
- **Claude bumps: re-verify that `proxy/services/mcp/skill_format.split_frontmatter` still matches the CLI loader's frontmatter rule.** The rule: one leading byte-order mark dropped, the fence closed at the first `---` after the opening line (`/^---\s*\n([\s\S]*?)---\s*\n?/`). The SKILL.md scrub is a security boundary only while the platform and the CLI agree on what is frontmatter (`tests/mcp/test_skill_format.py`).
- **A new Claude default model needs the CLI that knows it.** Probe `claude --model <id> -p` on the new binary (an older one answers `unrecognized_model`). Check that the flags the spawns pass exist on the previous pin too, so a host mid-reconcile still spawns: `--system-prompt-snapshot off`, `--setting-sources user`, `--strict-mcp-config` and the Codex TUI's `--no-daemon`.
- **Claude bumps: check the built-in mods.** An empty `enabledPlugins` leaves Claude Code's built-in plugins on (2.1.287 and later). Every built-in but the five the platform keeps is off by name in `core/layers/cli/cli_start_settings.DISABLED_BUILTIN_PLUGINS`, one copy the satellite runs vendored (`satellite/_vendored/cli_start_settings.py`). The five are `cc-plugin-agents-md`, `cc-plugin-diff`, `cc-plugin-telemetry` and the managed-only `cc-plugin-sec-default` and `cc-plugin-hipaa-default`. So a remote flag cannot switch on one that shipped dark. The probe is the `@builtin` ids the new binary names, and the plugins a `-p` run's init frame and a terminal's `--debug` log list under the platform's settings. A new built-in joins the list unless the platform decides to keep it on.
- **Codex bumps: check the TUI stays embedded.** `daemon_auto_start` is on by default since 0.157: a shared background server with its own Codex install, outside the pin. Both TUIs pass `--no-daemon`, and no `packages/` directory appears under the session's `CODEX_HOME` after a TUI start.
- **Codex bumps: re-run the inner-sandbox mountpoint test** with the new binary, from the repo root: `CODEX_BIN=<the new codex> proxy/venv/bin/python -m pytest proxy/tests/execution/test_codex_inner_sandbox.py`. Codex's own sandbox mounts over named folders of every writable root. A folder it adds that the read-only user folder lacks breaks the first command of every chat (`.aws` from 0.160). Such a folder joins the pre-created list in `proxy/core/sandbox/sandbox.py`.
- **Codex bumps: re-read the summary request.** `turn/start` must still take `summary` (`ReasoningSummary`). The bundled catalog's `default_reasoning_summary` and `supports_reasoning_summary_parameter` decide whether a model sends one (`codex debug models`). A model newly marked as not taking it shows no reasoning text. A refusal wording that changes must still match `helpers.summary_refused` and its satellite twin (`proxy/core/layers/codex/helpers.py`, `satellite/sessions/codex_session.py`).
- **Codex bumps: re-read the collaboration mode and the question tools.** In the `--experimental` schema dump, `TurnStartParams` must still carry `collaborationMode` and its `Settings` must still require `model`. A `<proposed_plan>` reply in Plan must still become a `plan` item (the probe under "Headless request_user_input + Plan mode" in the Codex page). `request_user_input` and `request_user_input_async` must still run PreToolUse (`core/src/tools/registry.rs`), and a new question tool joins the `question` role.
- **Codex bumps: read the approval kinds and the patch parser** (`proxy/auth/patch_files.py`). `item/commandExecution/requestApproval` carries `kind`. `writeStdin` is the terminal-input card (`CodexTerminalInput`), and an unknown kind is judged as `Bash` (`codex_approvals.approval_to_tool`).
- **A new Codex default model needs the CLI whose catalog lists it and its effort prefixes.** The pinned Codex's bundled catalog must list the id (an older catalog refuses it). `core/layers/codex/helpers.py` must unlock its `max` and `ultra` by the exact id (`gpt-6.1-sol` does not match `gpt-6-sol`).
- **Codex bumps: probe a resume across a provider change** (naming `modelProvider` refuses a changed one).
- **Codex bumps: which models listen** (`codex debug models`).
- **Codex bumps: diff `CodexErrorInfo`** (`v2/shared.rs`). A value that ends a turn for a reason the platform names joins `codex/translator._ENDING_INFO` (0.160's `tooManyDenials` → `declined`/`denials`). Any other stays a plain ERROR.
- **Claude bumps: record the Stop input's `background_tasks`** with a logging Stop hook (the binary is compiled), on a turn that leaves a background command, a Monitor and a sub-agent running. Its labels must match `core/session/background_leash.TERMINAL_WORK_KINDS`. A job's end in an idle TUI must run a wake turn whose Stop lists what remains. A headless process keeps its background command running while its stdin is open.
- **Claude bumps: check the limit wording and the account tools.** A new usage-limit notice must match `turn_ending._LIMIT_RE`, `scheduler/lanes._limit_notice` and `pool_rests._LIMIT_ERROR_MARKERS`. Its brief throttle must match `turn_ending._BRIEF_THROTTLE`. A new claude.ai tool that acts on the signed-in account joins `DISALLOWED_BUILTIN_TOOLS` (the Artifact tools, 1.7.1).
- **Claude bumps: walk a headless Plan chat.** A call the gate allows in Plan (an open-tier MCP tool such as `display_ui`, a `memory` write) must run there, and the plan review must appear. From 2.1.299 the CLI asks again for such a call. The Plan spawns pass `--permission-prompt-tool stdio`, and `core/session/engine_prompts` answers that ask from the gate's record of what it allowed. Bypass beside the plan mode works in a terminal only, where it opens the acceptance screen. On each bump re-read the ask's `decision_reason_type` values (`engine_prompts._PLAN_FLOOR_REASONS`, and under bypass `_HOOK_CHECK_REASONS`: the asks for an `rm` its safety check cannot clear) and `useAutoModeDuringPlan` (off in the settings). Check that ExitPlanMode's answer still takes `updatedPermissions` `setMode` (a chat that started in Plan implements in the chosen mode).
- **Claude bumps: probe the start's doors** (the same text at every start). A stdin message with `isSynthetic` and `shouldQuery` false must still be stored as a meta message and run no model call. It must answer with a success result with no content, and not be drawn at a resume. A compaction inside a headless turn must still run the `SessionStart` hook with the `compact` source before `compact_boundary`. Its answer must be read by the model and not drawn at a resume.
- **Claude bumps: read the frames a hook prints** (`hook_*`, the 30 s `tool_progress` heartbeat): none becomes a row.
- **Claude bumps: list what the binary keeps in its folder.** On an empty `CLAUDE_CONFIG_DIR`, a `-p` turn and a terminal make only own files (`dev-mods`, guarded) or `SessionHomeSpec.links`, no link turned folder: homes go.
- **A CLI bump on npm 12**: install it globally with `--allow-scripts=<package>` under npm 12 (it refuses the flag on a project-scoped install) and run `--version`. Without the flag Claude Code's stub exits 126. A release that moves its binary into a dependency's install script needs that package allowed too.
- **A new direct-llm builtin needs its hosted-relay row first** (the relay's `relay_vendors.py`, deployed before the release that lists it): the relay prices per model and rejects unknown ids.

## Downstream community repos

```
COMMUNITY_MCPS_VERSION=v1.0.0
COMMUNITY_AGENTS_VERSION=v1.0.0
```

Tagged releases of the `OtoDock/community-mcps` and `OtoDock/community-agents` repos, recorded here as the catalog versions validated against this platform release. These are real tags on those repos: bump the value here only after tagging the catalog repo.

## Protocol versions

```
SATELLITE_VERSION=0.5.218
MIN_SATELLITE_VERSION=0.5.218
```

Wire-protocol version between platform and satellite daemon, bumped on every wire-protocol change. `SATELLITE_VERSION` here mirrors the authoritative `satellite/config.py::SATELLITE_VERSION`. The proxy reads that file (not this one) for its latest-version push, so update both when bumping.

`MIN_SATELLITE_VERSION` mirrors the floor in `proxy/ws/satellite.py`, the oldest satellite the platform lets connect. A satellite below it is pushed the update at its first sign-in, which ends its sessions. With automatic updates off or paused it is refused until an admin clicks Update now, on a plaintext link until the installer runs again. A major release raises the floor to its own `SATELLITE_VERSION` (the release gate's satellite floor check). Any release may raise it when it removes a path older satellites need, or when a security rule holds only in the machine's own program.

## Database schema version

The platform manages this internally via PostgreSQL `schema_version` table + idempotent `run_migrations()`. Not surfaced here: bumping migrations doesn't require a `VERSIONS.md` change.

## Docker floors

```
COMPOSE_FLOOR_VERSION=2.26.1
COMPOSE_FLOOR_SHA256=2f61856d1b8c9de29ffdaedaa1c6d0a5fc5c79da45068f1f4310feed8d3a3f61
```

The oldest Docker the install scripts accept is Docker Engine 26 (API 1.45) with Docker Compose 2.26. `install.sh`, `upgrade.sh`, `scripts/compose.sh` and `dev-setup.sh` check both (the document editor's key is one file of a volume, a `subpath`). `proxy/tests/deploy/test_compose_topology.py` holds their Compose check to this pin's minor. Before each release the candidate is booted fresh with Compose `COMPOSE_FLOOR_VERSION` (`https://github.com/docker/compose/releases/download/v<version>/docker-compose-linux-x86_64`). The download is refused unless its sha256 is `COMPOSE_FLOOR_SHA256`, the value the release's own `.sha256` file and `checksums.txt` carry. So the Compose floor is a tested promise. The engine floor is checked by the scripts and never booted there. A floor, never bumped with the other pins (the versions sweep has no upstream for it): it moves only with the floor the scripts check.

---

## Test tools

```
PWSH_VERSION=7.6.10
PWSH_SHA256_LINUX_X64=7.6.10:e261cabc91c78a9afe8d1e5f24731ab0d38204735ab2ec94b0af55102652e10d
```

The tests run `satellite/runner.ps1` under PowerShell: the LTS Linux tarball, checked by SHA-256.

## Update procedure

When bumping any version above, follow the full per-pin upgrade
cascade (a bump is rarely a one-line edit). The short form:

1. **Update this file**.
2. **Regenerate any affected lockfiles**: Python deps via `uv pip compile --python-version <ver>`, dashboard via `npm install`. On a **Python minor** bump, regenerate the `mcps/custom/*` lockfiles too. A Python patch release changes no lockfile. A `UV_VERSION` bump recompiles every lockfile once, with no upgrade flag.
3. **Mirror toolchain pins into the install scripts** where they're carried as defaults. The Docker build runs `install-baseline-tools.sh` before VERSIONS.md is in the image, and the `.ps1` carries its own defaults for Windows hosts. The pins are `UV_VERSION`, `PNPM_VERSION`, `BUN_VERSION`, `SYMPY_VERSION`, `PIPX_VERSION`, `NODE_VERSION` (the `.sh` takes its major for the NodeSource line), `CLAUDE_CODE_VERSION`, `CODEX_VERSION` and the SHA-256 rows. `proxy/tests/execution/test_engine_descriptor.py` holds every one equal to its row. The image pins (tag and digest) have mirrored defaults too (`test_the_image_defaults_mirror_the_pins`, same file):
   - The `ARG PYTHON_IMAGE` / `ARG NODE_IMAGE` of the four Dockerfiles.
   - The `${POSTGRES_IMAGE:-…}` literals of both compose files and `scripts/dev-setup.sh`.
   - CI's Postgres service images.
   - `dev-setup.sh`'s `PYTHON_VERSION`/`NODE_VERSION` fallbacks.
4. **Test** end-to-end. Base images → rebuild + offline smoke. CLI versions → a dashboard chat through that path.
   - Satellite bumps: pair a fresh satellite, run a turn.
5. **Bump `OTODOCK_VERSION`** on a breaking change. **Tag a release** (`git tag v0.X.Y && git push --tags`).

## Versions pinned ELSEWHERE (index)

`VERSIONS.md` is the source only for the shared toolchain above. These are pinned
in their own files (one place to *see* them, but not owned here):

- **Library deps**: `proxy/`, `phone/`, `satellite/requirements.txt`, `audio/pyproject.toml` and `mcps/custom/*/requirements.txt` (all `==`, regenerated from `requirements.in` via `uv pip compile`), and `dashboard/package-lock.json` (npm-managed). **Regenerate, never hand-edit.** Watch for **major** bumps: backend `fastapi`/`starlette`/`sse-starlette`/`pydantic`, frontend `react`/`vite`/`tailwindcss`/`typescript`.
- **Third-party compose images**: pinned directly in `docker-compose.yml` (not via a `*_IMAGE` var), each by tag and manifest-list digest like the base images. Bump deliberately, not opportunistically.
  - `collabora/code:26.04.5.1.1` is the editor and preview of Office files.
    - `mcps/custom/file-tools-mcp/docker-compose.yml` carries the same tag and digest for a native install's Collabora and its key one-shot. The two files move together.
    - Since 26.04 the image has no shell (user 1001, its own entrypoint `coolwsd --use-env-vars`). So both files pass every setting as environment, run in copy mode (`mount_jail_tree=false`) and mount the WOPI proof key from a volume as a single file. That needs Docker Engine 26 and Docker Compose 2.26 or later.
    - Both turn background save off, as a forked save on 25.04.10.3.1 could hang past its timeout and drop the edit.
    - Both mount a script over the image's `browser/dist/welcome/welcome.js` that closes the welcome dialog. On Docker it is a file of the key's volume, which the key's one-shot writes. On a native install it is `collabora-welcome.js` beside the compose file. It is never a compose `configs` entry: Compose 2.26 to 2.3x copy one into the created container before the one-shot has written the key, failing the first start. So a bump re-checks the welcome override's path.
    - The file tools also render and recalculate documents through this Collabora's convert-to. So a bump re-checks that `/hosting/capabilities` offers it. A bump also regenerates the Collabora function table in `mcps/custom/file-tools-mcp/formats/xlsx/functions.py`, measured per version.
    - The dashboard writes two of the editor's own browser settings before each load of its frame: `darkTheme` and `darkBackgroundForTheme.dark` (`dashboard/src/components/chat/media/editorPrefs.ts`, the white page in dark mode). So a bump re-checks both names in the image's `browser/dist/global.js`.
    - The document pane's Download as PDF and CSV go through file-tools' `POST /convert` and the same convert-to.
  - `tecnativa/docker-socket-proxy:v0.5.0` is the Docker-socket allowlist shim, the Docker-access **security boundary**.
    - v0.5.0 moves the engine to haproxy 3.4 and adds pause and unpause flags that default off. That changes nothing here: `CONTAINERS=1` with `POST=1` passes those two paths.
    - The allowlist env semantics are unchanged: `CONTAINERS/IMAGES/NETWORKS/VOLUMES/POST` + default-deny. An allowlist-matrix + real container-lifecycle smoke verifies them before each bump. For v0.5.0: the same answers on 32 probes as v0.4.2, and a community Docker MCP installed, restarted and removed through it.
    - Note the tag is `v`-prefixed from 0.4.x on.
    - Bump deliberately + re-smoke the boundary, never opportunistically.
- **Docker-MCP runtimes**: each Docker MCP carries its own runtime, independent of the platform (the startup reconciliation skips them). Only file-tools + camoufox are *ours* to track (file-tools in-repo, camoufox via the community repo). The rest are community MCPs wrapped for compat.
  - `mcps/custom/file-tools-mcp`:
    - Its Python base is `PYTHON_IMAGE`, passed by the release build, the Dockerfile's `ARG` default held equal to the row.
    - Its LibreOffice, tesseract and fonts are Debian packages of that base's release, unpinned (LibreOffice 25.2 on Debian 13). The function table in `formats/xlsx/functions.py` and the font alias table in `fonts.py` are measured against that LibreOffice, so a release change regenerates them.
    - Documents render and recalculate in the Collabora above first, and in that LibreOffice 25.2 only when no Collabora answers.
    - Cambria is drawn by **Caladea 1.002**, not Debian's 1.001 (the metrics Collabora uses). The Dockerfile downloads it from the LibreOffice source mirror, pinned by `CALADEA_SHA256=c48d1c2fd613c9c06c959c34da7b8388059e2408d2bb19845dc3ed35f76e4d09`, its Apache-2.0 text beside it. Back to `fonts-crosextra-caladea` once Debian ships 1.002.
    - The schema check reads the 26 ECMA-376 5th edition Part 4 transitional XSDs, copied unchanged into `ooxml/xsd/ecma/` with their NOTICE. It also reads a short `ooxml/xsd/xml.xsd` of its own for the `xml:` attributes (fixed by the edition, never swept).
    - The image sets `OPENBLAS_NUM_THREADS=1` so a worker importing numpy stays inside its address-space limit. That is an environment setting, not a version, kept with the image.
  - `render-browser/` (the image `otodock-render`, base `PYTHON_IMAGE`): **`playwright==1.63.0` with its `chromium-headless-shell` build** draws the apps' rendered checks. Its iptables, gosu and util-linux are the base's Debian packages, unpinned. A Playwright bump is the `requirements.in` edit, the lockfile and an image rebuild. Camoufox's locked 1.62.0 is another image.
  - `mcps/community/camoufox`: python:3.13, with camoufox, playwright and `@playwright/mcp` pinned together. **Sourced from the `OtoDock/community-mcps` repo + CI→GHCR**. The `mcps/community/` copy here is a gitignored runtime artifact.
  - `m365-mcp` (the vendor's own image), etc.
- **Custom MCP system requirements**: each MCP's `manifest.json` `system_requirements` (`node_min` + OS packages, and no `python_min`: that comes from the package's upstream `requires-python`).
