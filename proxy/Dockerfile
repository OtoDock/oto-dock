# syntax=docker/dockerfile:1
#
# OtoDock proxy image — the containerised platform (deployment topology T2).
#
# Build from the REPO ROOT (it needs scripts/, mcps/, VERSIONS.md):
#     docker build -f proxy/Dockerfile -t otodock-proxy .
#
# This image is for T2 (Docker-Compose self-host) — the proxy runs as a
# container that drives sibling MCP containers through a docker-socket-proxy.
# The live bare-metal install (T1) does NOT use this image; it keeps running the
# proxy as a host process (systemd, proxy/setup.sh).
#
# Layout mirrors the bare-metal install root (/opt/otodock) so config_paths.py's
# PLATFORM_ROOT-relative paths (mcps/, config.env, VERSIONS.md) resolve
# identically:
#     /opt/otodock/proxy   — app code + venv          (this build)
#     /opt/otodock/mcps     — MCP manifests (baked)     (this build)
#     /opt/otodock/agents   — user data                 (named volume, runtime)
#     /opt/otodock/config.env — secrets                 (bind/volume, runtime)
#     /opt/otodock/bin      — proxy-only ffmpeg/ffprobe (OUTSIDE the sandbox)
#
# RUNTIME MODEL: the proxy runs as the NON-ROOT `oto` user (uid 1000), matching
# the bare-metal install, so the bwrap'd agent is non-root with zero Linux
# capabilities. Rootless bwrap inside a container needs three Docker relaxations
# (set in the compose, not here):
#     security_opt: [seccomp=unconfined, apparmor=unconfined, systempaths=unconfined]
# for, respectively: user-namespace creation, mount-propagation, and mounting a
# fresh isolated /proc. NO cap_add (SYS_ADMIN dropped), NOT --privileged. Net a
# privilege REDUCTION vs a root-run proxy.

ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90
ARG NODE_IMAGE=node:26.13.1-trixie-slim@sha256:e6bedef217677b276c591795e169840edd9096dbf13f29df8ef8d1856b8820bc

# --- Node stage: source the pinned Node (same Debian release and glibc as the base) ---
FROM ${NODE_IMAGE} AS node

# --- Dashboard build stage: compile the SPA (only dist/ is copied forward) ---
# The proxy serves the built dashboard from DASHBOARD_DIST when present (app.py).
# node_modules (~220 MB) stays in this throwaway stage; only the ~10 MB dist/
# lands in the final image. Uses relative API paths → no build-time env needed.
# (The ~18 MB wake-word wasm/model bundle is NOT here — it ships inside
# proxy/assets/kws via the `COPY proxy/` below, deliberately outside dist/ so
# `cap sync` never copies it into the APK.)
# Pinned to $BUILDPLATFORM: dist/ is arch-neutral JS, so there is no reason to
# rebuild (or, under QEMU, emulate) this stage per target architecture. The
# `node` stage above must NOT do this — it donates target-arch binaries.
FROM --platform=$BUILDPLATFORM ${NODE_IMAGE} AS dashboard
WORKDIR /build
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci
COPY dashboard/ ./
RUN npm run build

# --- Base: the system, the runtimes and the deps every later stage shares ---
FROM ${PYTHON_IMAGE} AS base

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # Freeze the bundled CLIs (Claude Code auto-update off — see VERSIONS.md).
    DISABLE_AUTOUPDATER=1 \
    # Proxy-side media tooling lives OUTSIDE the sandbox-mounted system dirs.
    OTO_FFMPEG_PATH=/opt/otodock/bin/ffmpeg \
    OTO_FFPROBE_PATH=/opt/otodock/bin/ffprobe

# Docker CLI + compose plugin — the proxy drives sibling MCP containers via
# `docker compose` over the socket-proxy (DOCKER_HOST=tcp://...). CLI only; no
# daemon. Docker's apt channel for the base's own Debian release (its codename
# read from /etc/os-release, so a base move needs no edit here).
# (wget is a prerequisite of install-baseline-tools.sh's gh-repo step — present
# on bare-metal/satellite hosts, absent from the slim base, so add it here;
# libgomp1 is the OpenMP runtime onnxruntime loads for the language identifier;
# libatomic1 is linked by Node's own binary since 26, so Node comes after it.)
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl wget gnupg libgomp1 libatomic1 \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
 && chmod a+r /etc/apt/keyrings/docker.asc \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
 && rm -rf /var/lib/apt/lists/* \
 && docker --version && docker compose version

# Node from the pinned image (binaries + global modules; recreate npm/npx).
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && node --version && npm --version

# Baseline agent tooling — the single shared installer (git, gh, uv, pnpm, Bun,
# sympy, bubblewrap, poppler-utils, sqlite3, the pinned claude/codex CLIs, the
# git credential helper, passt/iproute2 (required), xfsprogs (best-effort)).
# Debian 13's own passt meets PASST_MIN_VERSION, but the image carries the
# pinned release, built from its tag: the pasta that image-boot-check.sh proves
# and the releases were tested on. OTODOCK_PASST_BUILD=required fails the build
# rather than ship any other pasta.
# Same script the satellite + bare-metal installs run, so the sandbox sees
# identical tools everywhere. Only the installer and the one file it reads beside
# itself are copied here: this layer and every heavy one after it stay cached when
# any other script changes, and the rest of scripts/ comes with the app code below.
# (VERSIONS.md is NOT needed here — the installer carries its own
# pinned defaults (uv, pnpm, Bun, sympy, the CLIs; the mirror tests hold them
# equal; Node comes from the node stage above, so its Node step is skipped) —
# so it's copied later to keep doc edits from busting this expensive layer.)
COPY scripts/install-baseline-tools.sh scripts/oto-git-credential-helper /opt/otodock/scripts/
RUN OTODOCK_PASST_BUILD=required bash /opt/otodock/scripts/install-baseline-tools.sh \
 && rm -rf /var/lib/apt/lists/*

# Proxy-side ffmpeg/ffprobe — installed then MOVED out of /usr/bin into
# /opt/otodock/bin so the agent bwrap (which RO-mounts /usr,/bin,/lib,/sbin)
# cannot reach the binary. The shared libs stay in /usr/lib (harmless — not
# runnable tools). The proxy finds them via OTO_FFMPEG_PATH/OTO_FFPROBE_PATH.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /opt/otodock/bin \
 && mv /usr/bin/ffmpeg /usr/bin/ffprobe /opt/otodock/bin/ \
 && /opt/otodock/bin/ffmpeg -version > /dev/null

# Proxy Python deps into a venv (parity with bare-metal; keeps the proxy's heavy
# deps OUT of the sandbox-visible system site-packages). requirements.txt copied
# first so the pip layer caches across app-code edits.
COPY proxy/requirements.txt /opt/otodock/proxy/requirements.txt
RUN python -m venv /opt/otodock/proxy/venv \
 && /opt/otodock/proxy/venv/bin/pip install --upgrade pip \
 && /opt/otodock/proxy/venv/bin/pip install -r /opt/otodock/proxy/requirements.txt

# The proxy also needs the `oto-audio` CORE (cloud STT/TTS for chat audio,
# phone config, and the local language identifier with its ONNX runtime) —
# an editable local package that is NOT in requirements.txt. Install the base
# only: the `[localmodels]` extra (transformers, Smart Turn's feature stack)
# is phone-only. Its own dir (changes rarely) for layer
# caching. Mirrors proxy/setup.sh on bare-metal — both install paths pull this.
COPY audio/ /opt/otodock/audio/
RUN /opt/otodock/proxy/venv/bin/pip install -e /opt/otodock/audio

# The compute service is this image started as the platform's own compute
# machine (proxy/compute_start.py): the satellite runs from a venv of its own
# (psutil, setproctitle), as on a bare-metal install. bwrap, pasta and ip
# come from the baseline tools above.
COPY satellite/requirements.txt /opt/otodock/satellite-requirements.txt
COPY satellite/requirements-exit.txt /opt/otodock/satellite-requirements-exit.txt
RUN python -m venv /opt/otodock/satellite/venv \
 && /opt/otodock/satellite/venv/bin/pip install --no-cache-dir -r /opt/otodock/satellite-requirements.txt \
 && /opt/otodock/satellite/venv/bin/pip install --no-cache-dir -r /opt/otodock/satellite-requirements-exit.txt \
 && rm /opt/otodock/satellite-requirements.txt /opt/otodock/satellite-requirements-exit.txt

# --- The bundled tools' environments, built by the platform's own bootstrap ---
# The same scan, interpreter pin and markers as a boot's, so a container's first
# start reads every tool fresh and builds nothing. Only /tools-out leaves this
# stage: the scratch folders keep the secrets `config` generates on import out
# of the image, and uv's cache stays behind with the stage.
FROM base AS tools
WORKDIR /opt/otodock/proxy
COPY proxy/ /opt/otodock/proxy/
COPY mcps/ /opt/otodock/mcps/
RUN mkdir -p /tmp/build \
 && PLATFORM_DATA_DIR=/tmp/build PLATFORM_CONFIG_DIR=/tmp/build \
    /opt/otodock/proxy/venv/bin/python -m services.mcp.mcp_venv_bootstrap --build-image /tools-out

# --- Final image ---
FROM base

# Satellite source — the proxy reads its SATELLITE_VERSION at boot (ws/satellite.py)
# and serves it as the pairing tarball (api/remote/satellite_package.py). Source only;
# .dockerignore strips its venv/__pycache__. Should the tree ever be absent,
# the proxy degrades gracefully — see ws/satellite.py::satellite_source_available.
COPY satellite/ /opt/otodock/satellite/

# App code + scripts + MCP manifests + VERSIONS.md (baked). Volumes/binds overlay
# agents/ + config.env at runtime. .dockerignore strips secrets, user data, venvs,
# sessions, logs. VERSIONS.md last so doc edits don't bust the layers above.
COPY scripts/ /opt/otodock/scripts/
COPY VERSIONS.md /opt/otodock/VERSIONS.md
COPY proxy/ /opt/otodock/proxy/
COPY mcps/ /opt/otodock/mcps/

# Built dashboard SPA — served by the proxy from DASHBOARD_DIST
# (=/opt/otodock/dashboard/dist). Only the compiled output is copied (the build
# stage's node_modules is discarded).
COPY --from=dashboard /build/dist /opt/otodock/dashboard/dist

# Create the non-root runtime user + hand it ownership of /opt/otodock — done
# LAST so the expensive apt/install-baseline/venv layers above stay cached (the
# user is needed only at runtime). uid/gid 1000 is the cross-container file-
# ownership CONTRACT for the shared agents volume — file-tools' `mcp` user is
# also uid 1000 (username cosmetic; only the number matters).
#
# Chown everything EXCEPT the venv: the proxy executes the venv read-only (root-
# owned + world-readable is fine for uid 1000), and a `chown -R` over it would
# copy-up ~400 MB into a fat layer. Everything else (app code, mcps, dashboard,
# bin, …) is small and is owned by 1000 so the runtime can read/execute it AND
# create its writable children — proxy/sessions, recover-bin, media-cache,
# host-media-cache (lazy mkdir), mcps/*/.env. The agents volume +
# config.env are chowned at boot by the compose init sidecar (volumes start root-
# owned). Excluding venv also avoids __pycache__ EACCES noise on the app code.
RUN groupadd -g 1000 oto && useradd -u 1000 -g 1000 -m -s /bin/bash oto \
 && chown 1000:1000 /opt/otodock \
 && find /opt/otodock -mindepth 1 -maxdepth 1 ! -name proxy ! -name satellite \
      -exec chown -R 1000:1000 {} + \
 && find /opt/otodock/proxy /opt/otodock/satellite -mindepth 1 -maxdepth 1 ! -name venv \
      -exec chown -R 1000:1000 {} + \
 && chown 1000:1000 /opt/otodock/proxy /opt/otodock/satellite \
 && mkdir -p /opt/otodock/compute /opt/otodock/compute-link \
 && chown 1000:1000 /opt/otodock/compute /opt/otodock/compute-link

# The tools' environments from the stage above, owned as a boot's own build
# would leave them. After the chown: a chown -R over them would copy ~900 MB
# up into a second fat layer.
COPY --from=tools --chown=1000:1000 /tools-out/ /opt/otodock/mcps/

WORKDIR /opt/otodock/proxy
EXPOSE 8400

# Liveness — the proxy serves /health (200) once the database is migrated and
# uvicorn listens; the bundled tools' environments are already in the image,
# so a first boot holds no new work for them. The start period covers a long
# migration on a small host: compose stops waiting
# for the proxy the moment Docker calls it unhealthy, so the period matches
# what scripts/upgrade.sh itself waits. A success is still reported at once.
HEALTHCHECK --interval=10s --timeout=5s --start-period=300s --retries=6 \
  CMD ["sh", "-c", "curl -fsS http://localhost:8400/health || exit 1"]

# Drop to the non-root runtime user for the proxy process (and thus the bwrap'd
# agents, which inherit this uid → uid 1000, capability-less).
USER 1000:1000

# OCI image metadata. The version is a build arg the release workflow and
# the build overlay pass from VERSIONS.md, declared after every RUN so a new
# version never invalidates a cached layer.
ARG OTODOCK_VERSION=dev
LABEL org.opencontainers.image.title="OtoDock proxy" \
      org.opencontainers.image.description="The OtoDock platform: the API, the dashboard and the agent sandbox." \
      org.opencontainers.image.source="https://github.com/OtoDock/oto-dock" \
      org.opencontainers.image.url="https://otodock.io" \
      org.opencontainers.image.documentation="https://docs.otodock.io" \
      org.opencontainers.image.vendor="OtoDock" \
      org.opencontainers.image.licenses="FSL-1.1-ALv2" \
      org.opencontainers.image.version="${OTODOCK_VERSION}"

CMD ["/opt/otodock/proxy/venv/bin/python", "app.py"]
