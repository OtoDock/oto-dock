#!/bin/sh
# The render browser's start: the one step as root, then the server as
# `render`. Nothing serves without the wall: a firewall that fails stops the
# container here, and the server proves the wall again before it listens.
set -eu

if ! addr="$(/app/firewall.sh)"; then
    echo "render-browser: the firewall could not be written, so nothing serves" >&2
    exit 1
fi

# The capabilities of this step leave the bounding set for good, then the
# server and every browser it starts run as `render`.
exec setpriv --bounding-set -net_admin,-net_raw,-setpcap -- \
    gosu render env RENDER_PROXY_ADDR="$addr" python /app/server.py
