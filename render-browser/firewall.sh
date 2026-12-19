#!/bin/sh
# The render browser's output firewall, written as root before anything
# serves. Everything out is dropped first. Then the container's own
# 127.0.0.1, answers on connections already made, and the proxy's one
# address and port are let out, and every other attempt is refused at once:
# Docker's resolver at 127.0.0.11 too, so no name is looked up once the
# firewall stands. IPv6 is dropped whole but loopback, and a container with
# an IPv6 address that cannot be closed does not start. Any failure exits
# non-zero. Prints the proxy's address, which the server and its browser use
# in place of a name.
set -eu
# The root is read only: the legacy backend's lock lives on the tmpfs.
export XTABLES_LOCKFILE=/tmp/xtables.lock

url="${PROXY_URL:?PROXY_URL is not set}"
hostport="${url#*://}"
hostport="${hostport%%/*}"
host="${hostport%:*}"
port="${hostport##*:}"
if [ "$host" = "$hostport" ]; then
    port=80
fi
case "$port" in
    ''|*[!0-9]*) echo "firewall: the proxy's port is not a number: $port" >&2; exit 1 ;;
esac

# The hosts file first (extra_hosts names the proxy), then the resolver,
# before the firewall closes it.
addr="$(getent ahostsv4 "$host" | awk 'NR == 1 { print $1 }')"
if [ -z "$addr" ]; then
    echo "firewall: $host has no IPv4 address" >&2
    exit 1
fi

backend=""
for b in nft legacy; do
    if "iptables-$b" -w -S OUTPUT >/dev/null 2>&1; then
        backend="$b"
        break
    fi
done
if [ -z "$backend" ]; then
    echo "firewall: neither iptables backend answers" >&2
    exit 1
fi
v4="iptables-$backend -w"
v6="ip6tables-$backend -w"

$v4 -P OUTPUT DROP
$v4 -F OUTPUT
$v4 -A OUTPUT -o lo -d 127.0.0.1 -j ACCEPT
$v4 -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
$v4 -A OUTPUT -p tcp -d "$addr" --dport "$port" -j ACCEPT
$v4 -A OUTPUT -p tcp -j REJECT --reject-with tcp-reset
$v4 -A OUTPUT -j REJECT

if $v6 -P OUTPUT DROP 2>/dev/null && $v6 -F OUTPUT && $v6 -A OUTPUT -o lo -d ::1 -j ACCEPT; then
    :
elif grep -qv ' lo$' /proc/net/if_inet6 2>/dev/null; then
    echo "firewall: IPv6 is up and cannot be closed" >&2
    exit 1
fi

echo "render-browser: firewall written with iptables-$backend, out to $addr:$port alone" >&2
echo "$addr"
