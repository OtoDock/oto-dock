"""The registry of live dashboard connections: one entry per tab or device of a user,
its visibility, focus, platform and catalog subscriptions, and the lookups and
live-app pushes that read it."""

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import cast

from services.notifications.notify_queues import LiveQueue

logger = logging.getLogger("otodock.notifications")


# --- Per-connection state ---

@dataclass
class ConnectionInfo:
    """State for one WebSocket connection (one tab/device per user)."""
    connection_id: str
    queue: asyncio.Queue
    active: bool = True  # overridden by frontend immediately on ws.onopen
    platform: str = "web"  # the client_info word: "web", or "android" for every app
    # Visible-but-input-idle: the dashboard is open on a screen nobody has
    # touched for ~5 min (the FE's `user_idle {away: true}`). Distinct from a
    # plain-idle HIDDEN tab: an away connection's toast/sound plays to an
    # empty chair, so end-of-turn alerts also take the FCM leg for it, while
    # a hidden tab keeps suppressing the buzz (same-machine multitasking).
    away: bool = False
    # Live-app frames ride a second queue: the
    # notify queue is drained only between the viewed chat's turns, and a
    # push must reach the screen while the agent's own turn is running.
    live_queue: "LiveQueue | None" = None
    # What the tab shows right now (`focus` frame: surface + ids); cleared
    # when the tab hides or the connection drops, never stored anywhere.
    focus: dict | None = None
    focus_at: float = 0.0
    # The platform-catalog feeds an app on this tab asked for, as (agent,
    # feed) pairs (`catalog_subscribe` frames): a delta reaches a connection
    # only through one of these, so a tab with no such app costs nothing.
    # Dropped with the connection; the client re-sends after a reconnect.
    catalog_feeds: set[tuple[str, str]] = field(default_factory=set)
    # The agents the connection's person holds, read by the socket when it
    # registers and again at each revalidation (``set_connection_agents``,
    # on the loop): a chat's frames reach the connection only on one of
    # them (``for_chat``). ``every_agent`` is a platform admin's. A
    # connection whose agents were never set hears of no chat.
    agents: frozenset[str] = frozenset()
    every_agent: bool = False


# user_sub → list of all current WS connections for this user
_user_connections: dict[str, list[ConnectionInfo]] = {}


_FOCUS_SURFACES = frozenset({"chat", "home", "app"})


_FOCUS_ID_MAX = 64


# Catalog subscriptions one connection may hold (apps × feeds on one tab).
CATALOG_SUBS_MAX = 64


def register_user_connection(
    user_sub: str,
    connection_id: str,
    queue: asyncio.Queue,
    platform: str = "web",
    live_queue: "LiveQueue | None" = None,
    *,
    agents: Iterable[str] = (),
    every_agent: bool = False,
) -> None:
    """Track a new WS connection for this user, with the agents its person
    holds (``ConnectionInfo.agents``).

    Frontend sends the actual visibility state (``user_active``/``user_idle``) immediately on
    ``ws.onopen`` — the ``active=True`` default closes the window between register and the first
    visibility message.
    """
    conns = _user_connections.setdefault(user_sub, [])
    # Defensive: don't double-register the same connection_id.
    conns[:] = [c for c in conns if c.connection_id != connection_id]
    conns.append(ConnectionInfo(
        connection_id=connection_id,
        queue=queue,
        active=True,
        platform=platform,
        live_queue=live_queue,
        agents=frozenset(agents),
        every_agent=every_agent,
    ))


def set_connection_agents(user_sub: str, connection_id: str, agents: Iterable[str],
                          every_agent: bool) -> None:
    """The agents the connection's person holds, read again (the socket's
    revalidation, after its worker thread returns: on the loop)."""
    conn = get_connection(user_sub, connection_id)
    if conn is not None:
        conn.agents = frozenset(agents)
        conn.every_agent = every_agent


def hears_of(conn: ConnectionInfo, agent: str) -> bool:
    """Whether a chat on ``agent`` may reach this connection: its person
    holds the agent (``visibility.holds_place``, as the connection last read
    it), or is a platform admin."""
    return conn.every_agent or (bool(agent) and agent in conn.agents)


def for_chat(user_sub: str, agent: str) -> list[ConnectionInfo]:
    """The connections of ``user_sub`` that may hear of a chat on ``agent``:
    every loop over a person's connections for a chat's frames asks this,
    with no store read on the loop."""
    return [c for c in _user_connections.get(user_sub, []) if hears_of(c, agent)]


def unregister_user_connection(user_sub: str, connection_id: str) -> None:
    """Drop the connection from tracking. Removes the user entry if empty."""
    conns = _user_connections.get(user_sub)
    if not conns:
        return
    conns[:] = [c for c in conns if c.connection_id != connection_id]
    if not conns:
        _user_connections.pop(user_sub, None)


def set_connection_active(
    user_sub: str, connection_id: str, active: bool, away: bool = False,
) -> None:
    """Update the active/away flags for one connection (driven by the
    user_active / user_idle WS messages; ``away`` rides ``user_idle`` and is
    forced off for an active connection)."""
    for c in _user_connections.get(user_sub, []):
        if c.connection_id == connection_id:
            c.active = active
            c.away = away and not active
            # A hidden tab shows nothing; a visible tab nobody touches (a
            # wall display) keeps its focus.
            if not active and not away:
                c.focus = None
                c.focus_at = 0.0
            return


def set_connection_focus(user_sub: str, connection_id: str, focus) -> None:
    """Record what one tab shows (the dashboard's ``focus`` frame). Anything
    but a known surface with short ids is treated as no focus."""
    conn = get_connection(user_sub, connection_id)
    if conn is None:
        return
    clean: dict | None = None
    if isinstance(focus, dict) and focus.get("surface") in _FOCUS_SURFACES:
        clean = {"surface": focus["surface"]}
        for key in ("app_id", "chat_id"):
            value = focus.get(key)
            if isinstance(value, str) and 0 < len(value) <= _FOCUS_ID_MAX:
                clean[key] = value
        if clean["surface"] == "app" and "app_id" not in clean:
            clean = None
    conn.focus = clean
    conn.focus_at = time.monotonic() if clean else 0.0


def connection_focus(user_sub: str, connection_id: str) -> dict | None:
    """The focus of one connection (a chat turn reads the connection that
    sent it, so two devices never confuse each other)."""
    conn = get_connection(user_sub, connection_id)
    return dict(conn.focus) if conn and conn.focus else None


def user_focus(user_sub: str) -> dict | None:
    """The newest focus across the user's connections (a duplex turn or a
    phone call has no connection of its own; a wall display counts)."""
    best: ConnectionInfo | None = None
    for c in _user_connections.get(user_sub, []):
        if c.focus and (best is None or c.focus_at > best.focus_at):
            best = c
    return dict(cast("dict", best.focus)) if best else None


def push_live(user_sub: str, frame: dict, *, connection_id: str | None = None,
              chat_agent: str | None = None) -> int:
    """Queue a live-app frame on every connection of ``user_sub`` (active or
    not: a wall display idles into ``away`` and must still update), or on
    the one named. A full queue drops its oldest frame. Returns how many
    connections took the frame. ``chat_agent``: a chat's frame, for the
    connections that may hear of a chat on that agent (``hears_of``)."""
    count = 0
    for c in _user_connections.get(user_sub, []):
        if connection_id is not None and c.connection_id != connection_id:
            continue
        if chat_agent is not None and not hears_of(c, chat_agent):
            continue
        q = c.live_queue
        if q is None:
            continue
        if q.put(frame):
            count += 1
        else:
            logger.debug("live queue full for %s: push dropped", c.connection_id[:8])
    return count


def set_catalog_subscription(user_sub: str, connection_id: str, agent: str, feed: str,
                             on: bool) -> bool:
    """Add or drop one (agent, feed) pair on a connection. False when the
    connection is unknown or full."""
    conn = get_connection(user_sub, connection_id)
    if conn is None:
        return False
    key = (agent or "", feed or "")
    if not on:
        conn.catalog_feeds.discard(key)
        return True
    if key in conn.catalog_feeds:
        return True
    if len(conn.catalog_feeds) >= CATALOG_SUBS_MAX:
        return False
    conn.catalog_feeds.add(key)
    return True


def _catalog_match(conn: ConnectionInfo, agent: str, feed: str) -> bool:
    # An agent-less frame (the viewer's own feeds across agents) matches a
    # subscription to that feed under any agent.
    if not conn.catalog_feeds:
        return False
    if agent:
        return (agent, feed) in conn.catalog_feeds
    return any(f == feed for _, f in conn.catalog_feeds)


def catalog_subscribed(user_sub: str, agent: str, feed: str) -> bool:
    return any(_catalog_match(c, agent, feed) for c in _user_connections.get(user_sub, []))


def push_catalog(user_sub: str, agent: str, feed: str, frame: dict) -> int:
    """Queue a catalog frame on the user's connections that asked for the
    feed, and that may hear of the agent's chats when an agent is named
    (``hears_of``: a subscription outlives its person's removal). Returns how
    many took it."""
    count = 0
    for c in _user_connections.get(user_sub, []):
        if c.live_queue is None or not _catalog_match(c, agent, feed):
            continue
        if agent and not hears_of(c, agent):
            continue
        if c.live_queue.put(frame):
            count += 1
    return count


def set_connection_platform(user_sub: str, connection_id: str, platform: str) -> None:
    """Update the platform for one connection (from the client_info message)."""
    for c in _user_connections.get(user_sub, []):
        if c.connection_id == connection_id:
            c.platform = platform
            return


def get_active_connections(user_sub: str) -> list[ConnectionInfo]:
    return [c for c in _user_connections.get(user_sub, []) if c.active]


def get_all_connections(user_sub: str) -> list[ConnectionInfo]:
    return list(_user_connections.get(user_sub, []))


def has_active_connection(user_sub: str) -> bool:
    """True if at least one connection is currently active (visible + recent input)."""
    return any(c.active for c in _user_connections.get(user_sub, []))


def get_connection(user_sub: str, connection_id: str) -> ConnectionInfo | None:
    for c in _user_connections.get(user_sub, []):
        if c.connection_id == connection_id:
            return c
    return None
