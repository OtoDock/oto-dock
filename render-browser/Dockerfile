# The platform's render browser: a headless Chromium that draws an app's
# page for the platform's own checks, in a container that holds no agent's
# file and reaches the proxy alone. The base pin follows VERSIONS.md
# (PYTHON_IMAGE), as the file tools' does.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90
FROM ${PYTHON_IMAGE}

# The wall's tools (iptables, gosu, setpriv) and the fonts the file tools'
# image gives Chromium, so a picture reads the same as before the move.
RUN apt-get update && apt-get install -y --no-install-recommends \
    iptables gosu util-linux \
    fonts-liberation fonts-liberation-sans-narrow fonts-dejavu-core fonts-comfortaa \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# The server and every browser run as `render`, whose home is the job's
# tmpfs: the root is read only.
RUN useradd -u 1000 -d /tmp -M -s /usr/sbin/nologin render

WORKDIR /app
COPY requirements.txt .
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium-headless-shell \
    && chmod -R a+rX /opt/ms-playwright \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Noto, the sans-serif and serif the file tools' image gave Chromium (its
# fonts-noto-core): a page that names no font of its own draws as before.
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-core \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh firewall.sh server.py render.py wall.py ./
RUN chmod 0755 entrypoint.sh firewall.sh

ENV HOME=/tmp XDG_CACHE_HOME=/tmp/.cache XDG_CONFIG_HOME=/tmp/.config PYTHONDONTWRITEBYTECODE=1
EXPOSE 8941
# OCI image metadata, after every RUN so a new version never invalidates a
# cached layer.
ARG OTODOCK_VERSION=dev
LABEL org.opencontainers.image.title="OtoDock render browser" \
      org.opencontainers.image.description="The OtoDock render browser: draws an app's pages for the platform's checks." \
      org.opencontainers.image.source="https://github.com/OtoDock/oto-dock" \
      org.opencontainers.image.url="https://otodock.io" \
      org.opencontainers.image.documentation="https://docs.otodock.io" \
      org.opencontainers.image.vendor="OtoDock" \
      org.opencontainers.image.licenses="FSL-1.1-ALv2" \
      org.opencontainers.image.version="${OTODOCK_VERSION}"
ENV OTODOCK_VERSION=${OTODOCK_VERSION}

# Starts as root for one step: the firewall, then the drop to `render`.
# So no USER line: the firewall needs root, and entrypoint.sh then takes the
# network capabilities out of the bounding set (setpriv) and runs the server
# as `render` (gosu). The release gate accepts trivy's DS-0002 for this file
# alone (reviewed 2026-12-15).
ENTRYPOINT ["/app/entrypoint.sh"]
