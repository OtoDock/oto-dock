"""Async notification orchestration layer.

Routes delivery to WebSocket (toast) or native push (FCM/Web Push) and manages notification
scheduling. Targets (``audience``), connections (``connections``), their queues
(``notify_queues``) and the chat and file frames (``chat_broadcasts``, ``file_updates``) are
re-exported here.

## Routing model

Each WebSocket connection registers itself with a UUID ``connection_id`` and tracks its own
``active`` flag (driven by the frontend's visibilitychange + 5-min idle timer), an ``away``
flag (visible-but-input-idle — see ``ConnectionInfo``), and ``platform`` (``"web"`` or
``"android"``). A single user may have many simultaneous connections (laptop tab +
Android app + second monitor tab) — state is per-connection, not per-user.

Delivery is mutually exclusive:

* Any connection active (visible + recent input) → WS toast to **all** active connections, **no**
  native push. Inactive connections receive a silent inbox/badge update so their state stays
  current.
* No active connection → native push (FCM + Web Push) handles the alert. Connected-but-inactive
  WSes receive the silent update so the badge is correct when the user returns.

Every fire writes a ``notification_deliveries`` DB row, so the in-app inbox always reflects the
full history regardless of channel.
"""

import asyncio
import contextlib
import logging
import time  # noqa: F401
import zoneinfo
from collections.abc import Callable
from datetime import datetime
from typing import cast

import psycopg

import config
from auth import automations, roles
from core.session import session_kind

# Imported with the manager: its libraries (pywebpush, google-auth,
# requests) take about 0.3 s to load, which must never land on the loop at
# the first alert of a process.
from services.notifications import push_sender
from services.notifications.audience import (  # noqa: F401
    _audience,
    _on_offboard,
    _register_audience_invalidation,
    _store_audience,
    agent_audience,
    chat_status_targets,
    invalidate_audience,
    reset_audience_cache,
    resolve_targets,
)
from services.notifications.chat_broadcasts import (  # noqa: F401
    _send_move_frame,
    broadcast_chat_move_progress,
    broadcast_chat_moved,
    broadcast_chat_read,
    broadcast_chat_rows,
    broadcast_chat_status,
    broadcast_chat_title,
    broadcast_engine_switched,
    broadcast_goal_update,
    chat_focused_subs,
)
from services.notifications.connections import (  # noqa: F401
    CATALOG_SUBS_MAX,
    ConnectionInfo,
    _user_connections,
    catalog_subscribed,
    connection_focus,
    for_chat,
    get_active_connections,
    get_all_connections,
    get_connection,
    has_active_connection,
    hears_of,
    push_catalog,
    push_live,
    register_user_connection,
    set_catalog_subscription,
    set_connection_active,
    set_connection_agents,
    set_connection_focus,
    set_connection_platform,
    unregister_user_connection,
    user_focus,
)
from services.notifications.file_updates import (  # noqa: F401
    _file_batches,
    _file_flushes,
    _flush_file_batch,
    _send_file_updates,
    broadcast_file_updated,
    flush_file_updates,
)
from services.notifications.notify_queues import (  # noqa: F401
    LIVE_QUEUE_MAX,
    NOTIFY_QUEUE_MAX,
    LiveQueue,
    NotifyQueue,
    _notify_coalesce_key,
    _safe_put,
)
from storage.automation import notification_store
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock.notifications")


# --- Per-chat turn origin (which device sent the last user prompt) ---

# chat_id → (connection_id, platform). Drives end-of-turn alert routing:
# browser-origin chats ping THAT browser (even with the tab hidden) and never
# fire Android FCM; app-origin chats fire FCM when the app is backgrounded.
# In-memory — after a proxy restart fire_ephemeral falls back to the legacy
# activity-based rule until the chat's next user send.
_chat_turn_origin: dict[str, tuple[str, str]] = {}
# chat_id → the user whose connection sent the last prompt. In a shared chat
# that is not always the user the session was warmed for; an agent opening
# an app on "the user's screen" must mean the human who is actually there.
_chat_turn_user: dict[str, str] = {}


def set_chat_turn_origin(user_sub: str, chat_id: str, connection_id: str) -> None:
    """Record which connection (device) initiated the chat's current turn.
    Called at user-send time (warmup first prompt / chat / queued message)."""
    if not chat_id or not connection_id:
        return
    conn = get_connection(user_sub, connection_id)
    if conn:
        _chat_turn_origin[chat_id] = (connection_id, conn.platform)
        _chat_turn_user[chat_id] = user_sub


def chat_turn_origin(chat_id: str) -> tuple[str, str, str] | None:
    """``(connection_id, platform, user_sub)`` of the chat's last sender
    while that connection is still registered, else None."""
    origin = _chat_turn_origin.get(chat_id)
    user_sub = _chat_turn_user.get(chat_id, "")
    if not origin or not user_sub:
        return None
    if get_connection(user_sub, origin[0]) is None:
        return None
    return origin[0], origin[1], user_sub


# --- Agent identity in titles ---


def agent_label(agent_slug: str | None) -> str:
    """Human label for an agent in notification text: the display name when
    the slug resolves, else the slug itself (never empty for a truthy slug),
    as one line of bounded length (``plain_words.one_line``).
    Cached-dict read (``agent_store.get_agent``), safe on any thread; a cold
    cache loads the agents table, so a caller on the loop runs it in a
    worker thread."""
    if not agent_slug:
        return ""
    try:
        from storage.agents import agent_store
        row = agent_store.get_agent(agent_slug)
    except psycopg.Error:
        row = None
    from core.plain_words import NAME_LIMIT, one_line
    return one_line((row or {}).get("display_name") or agent_slug, NAME_LIMIT)


def turn_end_words(label: str, *, asked: bool, plan: bool = False) -> tuple[str, str]:
    """The end-of-turn notice's title and body: a turn that left a plan to
    review or asked the person a question waits for them (the words of the
    mid-turn ping and of the terminal), any other one finished."""
    if plan:
        return f"{label} needs your input", "Review the plan"
    if asked:
        return f"{label} needs your input", "Waiting for your answer"
    return f"{label} finished", "Response ready"


def push_title(title: str, agent_slug: str | None) -> str:
    """Title for the NATIVE push channel (FCM / Web Push), where there is no
    card header to say which agent a notification came from: prefix the
    agent's display name ("Alpha · Task done"). In-app surfaces keep the raw
    title — the panel/toast render an agent header instead. Skipped when the
    title already names the agent (display name OR slug, case-insensitive),
    so end-of-turn titles like "Alpha finished" are never double-labelled."""
    label = agent_label(agent_slug)
    if not label:
        return title
    lowered = (title or "").lower()
    if label.lower() in lowered or (agent_slug or "").lower() in lowered:
        return title
    return f"{label} · {title}"


# --- Notification firing ---


async def fire_notification(
    title: str,
    body: str,
    severity: str = "info",
    scope: str = "user",
    target: str | None = None,
    source: str = "mcp",
    source_id: str | None = None,
    notification_id: str | None = None,
    agent_slug: str | None = None,
    chat_id: str | None = None,
    href: str = "",
    audience: str | None = None,
) -> list[dict]:
    """Fire a notification to all resolved targets.

    Creates a delivery record per user (so the inbox is always populated regardless of channel)
    then routes to WS / native push per the mutually-exclusive policy in ``_deliver_to_user``.
    ``href`` is a dashboard path the row opens instead of the agent/chat deep link.
    ``audience`` narrows an agent-scope notification to the agent's users at
    or above that role (who is told). An agent-scope row's chat link reaches
    only the editor tier: a contributor or a viewer cannot open the agent's
    own chats, so their row carries no "open the chat".
    """
    user_subs = await run_db(resolve_targets, scope, target, audience)
    if not user_subs:
        logger.warning(
            "No targets resolved for notification: scope=%s, target=%s", scope, target
        )
        return []

    def _create_rows() -> list[tuple[str, dict]]:
        # One job for every inbox row, each its own transaction as before:
        # a recipient deleted since the targets were resolved costs their
        # row alone, never the others'.
        out: list[tuple[str, dict]] = []
        from core.session.visibility import SCOPE_AGENT
        openers = None
        if chat_id and scope == SCOPE_AGENT and target:
            openers = {sub for sub, role in notification_store.get_agent_members(target)
                       if roles.can_edit(role)}
        for user_sub in user_subs:
            try:
                out.append((user_sub, notification_store.create_delivery(
                    user_sub=user_sub, title=title, body=body, severity=severity,
                    scope=scope, source=source, notification_id=notification_id,
                    agent_slug=agent_slug, href=href,
                    chat_id=chat_id if openers is None or user_sub in openers else None,
                )))
            except Exception:
                logger.exception("notification delivery row for %s failed", user_sub[:8])
        return out

    created = await run_db(_create_rows)
    deliveries = [d for _, d in created]
    slot = _fan_out_slot()

    async def _one(user_sub: str, delivery: dict) -> None:
        async with slot:
            try:
                await _deliver_to_user(user_sub, delivery)
            except Exception:
                logger.exception("notification delivery to %s failed", user_sub[:8])

    await asyncio.gather(*(_one(u, d) for u, d in created), return_exceptions=True)

    # Update fired count if this came from a stored notification definition
    # (immediate-fire from create, scheduled fire, or manual /fire endpoint).
    # Then hard-delete the definition row if it's a one-time notification —
    # matches one-time task behaviour. Delivery records in
    # notification_deliveries are independent and remain in the user's inbox.
    if notification_id:
        await asyncio.to_thread(
            notification_store.update_notification_fired, notification_id
        )
        notif_row = await asyncio.to_thread(
            notification_store.get_notification, notification_id
        )
        if notif_row and notif_row.get("notification_type") == "one_time":
            if config.SCHEDULER_MODE != "standalone":
                unregister_notification(notification_id)
            await asyncio.to_thread(
                notification_store.delete_notification, notification_id
            )
            logger.debug("Cleaned up fired one-time notification: %s", notification_id)

    # The title is user-facing content (a window alert names the account and
    # its email): the log keeps the row id, not the text.
    logger.info(
        "Notification fired: id=%s, severity=%s, "
        "scope=%s, targets=%s",
        notification_id or 'ephemeral', severity, scope, len(deliveries)
    )
    return deliveries


async def tell_agent_managers(agent: str, *, title: str, body: str, source: str, href: str = "") -> int:
    """One notice to each manager of ``agent``; an agent with no manager
    tells the platform's admins instead. The count of notices that went
    out: one that fails is logged and the others still go."""
    from storage.identity import db_users
    managers = [m["sub"] for m in await asyncio.to_thread(db_users.get_agent_users, agent)
                if roles.can_manage(m.get("agent_role"))]
    sends: list[dict] = [{"scope": "user", "target": sub} for sub in managers] or [{"scope": "admin"}]
    sent = 0
    for where in sends:
        try:
            await fire_notification(title=title, body=body, severity="info", source=source,
                                    source_id=agent, href=href, **where)
            sent += 1
        except Exception:
            logger.exception("a notice of agent %s was not sent", agent)
    return sent


# Two callers never read and write one told mark at once.
_told_lock = asyncio.Lock()


async def tell_admins_once(mark: str, items: list[tuple[str, str, str]], *, title: str, source: str,
                           source_id: str, current: set[str] | None = None, severity: str = "info") -> int:
    """One notice to the admins naming each ``(slot, key, line)`` whose key
    the platform setting ``mark`` does not hold for its slot. The mark keeps
    one key per slot, a newer key in place of the older, and with
    ``current`` only those slots. The count of lines told."""
    import json

    from storage import database as task_store
    async with _told_lock:
        raw = await asyncio.to_thread(task_store.get_platform_setting, mark)
        try:
            told = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            told = {}
        if not isinstance(told, dict):
            told = {}
        fresh = [(slot, key, line) for slot, key, line in items if told.get(slot) != key]
        keep = {slot: key for slot, key in told.items() if current is None or slot in current}
        if fresh:
            await fire_notification(
                title=title, body="\n".join(line for _s, _k, line in fresh), severity=severity, scope="admin",
                source=source, source_id=f"{source_id}:" + ",".join(sorted(key for _s, key, _l in fresh)))
            keep.update({slot: key for slot, key, _line in fresh})
        if keep != told:
            await asyncio.to_thread(task_store.set_platform_setting, mark, json.dumps(keep, sort_keys=True))
    return len(fresh)


def _install_id() -> str:
    """This proxy's stable install id (the relay identity), tagged into every push
    so the Android app can route a notification to the matching installation. Empty
    string if unavailable — old apps ignore it and route to the active install.
    A store read: ``_install_id_async`` serves it from a per-process cache."""
    try:
        from services.billing.relay_client import get_install_id
        return get_install_id()
    except (ImportError, psycopg.Error):
        return ""


_install_id_value = ""
_install_id_flights: dict[int, asyncio.Future] = {}


async def _install_id_async() -> str:
    """``_install_id()`` read once per process on ``run_db`` (the id never
    changes once minted; an empty answer is retried next time), the first
    callers of a loop sharing one read."""
    global _install_id_value
    if _install_id_value:
        return _install_id_value
    loop = asyncio.get_running_loop()
    flight = _install_id_flights.get(id(loop))
    if flight is None:
        # The read is its own task and every caller, the first included,
        # awaits it shielded: a cancelled caller cancels nobody's read.
        async def _read() -> str:
            global _install_id_value
            value = await run_db(_install_id)
            _install_id_value = value
            return value

        flight = _install_id_flights[id(loop)] = loop.create_task(_read())
        flight.add_done_callback(lambda f: (_install_id_flights.pop(id(loop), None),
                                            f.cancelled() or f.exception()))
    return await asyncio.shield(flight)


# The fan-outs' concurrency: recipients delivered at once, per loop (a
# semaphore binds to the loop it first waits on). The pushes inside a
# delivery take ``push_sender._push_slot()``, never this one.
_FAN_OUT_CONCURRENCY = 8
_fan_out_slots: dict[int, asyncio.Semaphore] = {}


def _fan_out_slot() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slot = _fan_out_slots.get(id(loop))
    if slot is None:
        _fan_out_slots.clear()
        slot = _fan_out_slots[id(loop)] = asyncio.Semaphore(_FAN_OUT_CONCURRENCY)
    return slot


def _may_hear_of_chat(user_sub: str, chat_id: str) -> bool:
    """Whether the person holds a place on the chat's agent
    (``visibility.holds_place``); a chat that is gone asks nothing. Reads the
    store: off the loop."""
    from core.session.visibility import holds_place
    from storage import database as task_store
    chat = task_store.get_chat(chat_id)
    return chat is None or holds_place(user_sub, chat.get("agent") or "")


async def fire_ephemeral(
    user_sub: str, title: str, body: str, chat_id: str | None = None,
    *, interactive: bool = False, cli_attached: bool = False, mid_turn: bool = False,
    still_due: Callable[[], bool] | None = None,
) -> bool:
    """Fire an ephemeral turn-complete signal, routed to the device that
    STARTED the turn (recorded by ``set_chat_turn_origin`` at send time):

    * **Browser-origin chat** → a ``turn_complete`` WS frame to that browser
      connection — the frontend pings even when the tab is hidden or the chat
      is backgrounded — and normally no Android FCM. If the browser connection
      is gone, the alert is dropped (a browser chat never buzzes the phone).
      EXCEPTION: an ``away`` origin (dashboard visibly open, no input for
      ~5 min — the toast just played to an empty chair) falls through to the
      presence/FCM path IN ADDITION to the frame, so the phone hears about it
      unless another connection is actively used.
    * **App-origin chat** → nothing while the app is foregrounded (the open
      view shows the result); FCM when the app is backgrounded/disconnected.
      The Android side keeps the shade entry visible until the app next comes
      to the foreground — see ``NotificationService.handleEphemeral``.
    * **No recorded origin** (server/scheduler turn, or the proxy restarted
      since the send) → legacy activity rule: an actively-engaged connection
      means the in-app ping covers it; otherwise FCM.

    ``interactive=True`` (terminal turn ends, which have no pump and often no
    origin) overlays a presence rule on the FCM/silent fallthroughs: while ANY
    dashboard connection is active (visible + recent input), the alert takes
    the in-app path — a ``turn_complete`` frame to every active connection —
    instead of buzzing the phone. An active Android connection counts as
    presence (the foreground app ignores the frame and shows the result).
    Without active presence the FCM leg runs, and (interactive only, not
    cli_attached — that turn just rendered on the live terminal) every idle
    WEB connection still gets the frame so an open-but-unattended dashboard
    toasts alongside the push.

    ``cli_attached=True`` (an ``otodock``-CLI terminal owns the session) also
    IGNORES the recorded origin: a CLI attachment is not dashboard presence,
    and a stale origin left by a superseded dashboard viewer must never
    swallow the push. Without active dashboard presence the FCM always fires,
    even while the CLI terminal is open on the remote machine.

    ``mid_turn=True`` (a prompt that waits on the person while the turn
    runs) sends the origin browser's frame on its live queue: the socket
    streaming the chat drains that one during the turn, its notification
    queue only after it.

    ``still_due`` (an alert about a card that waits on the person) is asked
    after the reads this alert makes, right before its frame and again right
    before its push: a card answered during a read gets no alert. False
    when ``still_due`` withdrew the alert before anything went out, True
    otherwise.
    """
    if chat_id and not await run_db(_may_hear_of_chat, user_sub, chat_id):
        # No place on the chat's agent: nothing of it, a push included.
        logger.info("turn_complete: chat=%s user=%s → dropped (no place on its agent)",
                    chat_id[:8], user_sub[:8])
        return True
    if still_due is not None and not still_due():
        logger.info("turn_complete: chat=%s user=%s → dropped (answered meanwhile)",
                    (chat_id or "")[:8], user_sub[:8])
        return False
    frame = {
        "type": wire.TURN_COMPLETE, "chat_id": chat_id,
        "title": title, "body": body,
    }
    origin = None
    origin_away = framed = False
    if chat_id and not cli_attached:
        origin = _chat_turn_origin.get(chat_id)
    # One INFO line per alert with the routing decision — the only way to
    # diagnose "I never got the end-of-turn notification" from the proxy log
    # (2026-09-03): which device started the turn, whether it is still
    # connected/active, and which leg the alert took.
    _origin_desc = (
        f"{origin[1]}:{origin[0][:8]}" if origin else ("cli" if cli_attached else "none"))

    def _route(leg: str) -> None:
        logger.info(
            "turn_complete: chat=%s user=%s origin=%s interactive=%s → %s",
            (chat_id or "")[:8], user_sub[:8], _origin_desc, interactive, leg,
        )

    if origin:
        conn_id, platform = origin
        conn = get_connection(user_sub, conn_id)
        if platform != "android":
            if not conn:
                _route("dropped (origin browser connection gone)")
                return True
            if mid_turn and conn.live_queue is not None:
                conn.live_queue.put(frame)
            else:
                await _safe_put(conn.queue, frame)
            framed = True
            if not conn.away:
                _route("frame to the origin browser" + (" mid-turn" if mid_turn else ""))
                return True
            # Origin dashboard visibly open but input-idle: the frame above
            # keeps the local toast/sound, and the alert ALSO falls through
            # to the presence/FCM path so the phone hears about it.
            origin_away = True
        elif conn and conn.active:
            _route("silent (Android app in the foreground shows the result)")
            return True
        # app-origin backgrounded / away browser-origin → overlay / FCM below
    if interactive or cli_attached:
        active = get_active_connections(user_sub)
        if active:
            for c in active:
                await _safe_put(c.queue, frame)
            _route(f"frame to {len(active)} active connection(s)")
            return True
        if interactive and not cli_attached:
            # No active presence → the FCM leg below runs; idle-but-open web
            # dashboards still get the frame so they toast alongside the push
            # (the user may be looking after all). Skipped for cli_attached —
            # that turn just rendered on the live otodock terminal. The away
            # origin conn was already framed above; android conns alert via
            # FCM (their FE ignores the frame anyway).
            for c in get_all_connections(user_sub):
                if c.platform != "web":
                    continue
                if origin_away and c.connection_id == cast("tuple[str, str]", origin)[0]:
                    continue
                await _safe_put(c.queue, frame)
                framed = True
    elif (not origin or origin_away) and has_active_connection(user_sub):
        _route("silent (an active dashboard connection covers it)")
        return True  # legacy rule: an engaged device's in-app ping covers it

    try:
        from storage.automation import notification_store as ns
        # Deep link for the tap — same route rules as _deliver_to_user's
        # click_url. Ephemeral pushes historically carried NO link, so tapping
        # an end-of-turn notification just foregrounded the app on whatever
        # chat it already showed.
        click_url = "/"
        if chat_id:
            # Task chats open the chat page with task mode toggled on; the
            # /runs/{id} resolver redirect stays the agent-less fallback.
            if session_kind.is_task_chat_id(chat_id):
                click_url = f"/runs/{session_kind.run_id_of_chat(chat_id)}"
            try:
                from storage import database as task_store
                _chat = await asyncio.to_thread(task_store.get_chat, chat_id)
                _agent = (_chat or {}).get("agent")
                if _agent:
                    click_url = (f"/chat/{_agent}/{chat_id}?tasks=1"
                                 if session_kind.is_task_chat_id(chat_id)
                                 else f"/chat/{_agent}/{chat_id}")
            except psycopg.Error:
                pass  # link is best-effort — the push itself still matters
        subscriptions = await run_db(ns.get_push_subscriptions, user_sub)
        native = [s for s in subscriptions if s["platform"] in push_sender.NATIVE_PUSH_PLATFORMS]
        _tokens = len(native)
        payload = {
            "title": title,
            "body": body,
            "severity": "info",
            "ephemeral": True,
            "click_url": click_url,
            "install_id": await _install_id_async(),
        }
        if still_due is not None and not still_due():
            _route("no push (answered meanwhile)")
            return framed
        slot = push_sender._push_slot()

        async def _push(sub: dict) -> bool:
            async with slot:
                return await push_sender.send_fcm(sub["subscription_data"], payload, sub["platform"])

        _ok = sum(1 for r in await asyncio.gather(*(_push(s) for s in native),
                                                   return_exceptions=True) if r is True)
        _route(f"native push — app tokens={_tokens} sent={_ok}"
               + ("" if _tokens else " (no app push registration for this user)"))
    except Exception as e:  # noqa: BLE001  # the push is best effort, the in-app notification stands
        logger.warning("Failed to send ephemeral push to %s: %s", user_sub, e)
    return True


def _build_delivery_payload(delivery: dict) -> dict:
    """Shape the delivery dict for the WS event body. Shared by both notification and
    notification_silent events so the frontend can treat the payload identically."""
    return {
        "id": delivery["id"],
        "notification_id": delivery.get("notification_id"),
        "title": delivery["title"],
        "body": delivery["body"],
        "severity": delivery["severity"],
        "scope": delivery["scope"],
        "source": delivery["source"],
        "delivered_at": delivery["delivered_at"],
        "agent_slug": delivery.get("agent_slug"),
        "chat_id": delivery.get("chat_id"),
        "href": delivery.get("href") or "",
    }


async def _deliver_to_user(user_sub: str, delivery: dict) -> None:
    """Route a delivery via WS toast OR native push — never both.

    * Active connections → WS ``notification`` event (toast + sound on that device).
    * Inactive connections → WS ``notification_silent`` event (inbox + badge only, no alert).
    * No active connection at all → native push (FCM + Web Push) handles the alert.

    The DB row was already written in ``fire_notification`` before this is called, so the inbox
    always has the entry regardless of which path runs.
    """
    payload = _build_delivery_payload(delivery)
    active_conns = get_active_connections(user_sub)
    all_conns = get_all_connections(user_sub)
    inactive_conns = [c for c in all_conns if not c.active]
    # The catalog's ``notifications`` feed (apps showing the viewer's inbox).
    try:
        from services.apps import catalog
        catalog.notification_delivered(user_sub, delivery)
    except Exception as e:  # noqa: BLE001  # the catalog delta is best effort, the broadcast already went out
        logger.debug("catalog notifications delta: %s", e)

    if active_conns:
        # WS toast to every actively-engaged device.
        for c in active_conns:
            ok = await _safe_put(c.queue, {"type": wire.NOTIFICATION, "delivery": payload})
            if ok:
                logger.debug(
                    "Notification delivered via WS (active) to %s "
                    "conn=%s platform=%s: %s",
                    user_sub, c.connection_id[:8], c.platform, delivery['title']
                )
        # Silent inbox update to any inactive WS so its badge stays in sync.
        for c in inactive_conns:
            await _safe_put(c.queue, {"type": wire.NOTIFICATION_SILENT, "delivery": payload})
        return

    # No active connection — native push is the alert channel.
    push_attempted = False
    try:
        _agent = delivery.get("agent_slug")
        _cid = delivery.get("chat_id")
        if delivery.get("href"):
            click_url = delivery["href"]
        elif delivery.get("source") == "file_conflict" and _agent:
            # File-conflict notifications deep-link to the workspace Recover bin
            # (no chat_id); AgentChat reads ?recover=1 and opens the modal.
            click_url = f"/chat/{_agent}?recover=1"
        elif session_kind.is_task_chat_id(_cid):
            # Task notifications deep-link to the chat page with task mode on;
            # without an agent slug, the /runs/{run_id} resolver redirects.
            click_url = (f"/chat/{_agent}/{_cid}?tasks=1" if _agent
                         else f"/runs/{session_kind.run_id_of_chat(_cid)}")
        elif _agent and _cid:
            click_url = f"/chat/{_agent}/{_cid}"
        else:
            click_url = "/"
        await push_sender.send_to_user(user_sub, {
            # Native push has no agent header → the display name rides the
            # title (in-app rows keep the raw title + a header, see push_title);
            # the agent's row on a cold cache is a store read.
            "title": await run_db(push_title, delivery["title"], _agent),
            "body": delivery["body"],
            "delivery_id": delivery["id"],
            "severity": delivery["severity"],
            "click_url": click_url,
            "install_id": await _install_id_async(),
        })
        push_attempted = True
        logger.debug(
            "Notification delivered via native push to %s "
            "(no active connection): %s", user_sub, delivery['title']
        )
    except Exception as e:  # noqa: BLE001  # the push is best effort, the delivery row stands
        logger.warning("Push delivery failed to %s: %s", user_sub, e)

    # Silent inbox update to all connected-but-inactive WSes so the badge/inbox stay current
    # when the user returns to the dashboard.
    for c in all_conns:
        await _safe_put(c.queue, {"type": wire.NOTIFICATION_SILENT, "delivery": payload})

    if not all_conns and not push_attempted:
        logger.debug("No delivery channel for %s — entry remains in DB inbox only", user_sub)


# --- Scheduling ---

_scheduler_ref = None  # Set at startup


def fire_from_thread(**kw) -> None:
    """``fire_notification(**kw)`` from wherever the caller stands: on the
    loop, as a task; on a worker thread (a store write that found something
    to tell), handed to the platform's loop (``background.spawn_from_thread``).
    With no loop the notice is dropped with a warning, never raised into the
    writer. A notice that fails is named in the log on both roads."""
    from core import background

    async def _fire() -> None:
        try:
            await fire_notification(**kw)
        except Exception as exc:  # a notice that fails is told once, the writer goes on
            logger.error("The notice %r was not delivered: %s", kw.get("title"), exc, exc_info=exc)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        background.spawn(_fire(), name="notice", owner="notifications", at_stop=background.FINISH)
        return
    if not background.spawn_from_thread(_fire, name="notice", owner="notifications", at_stop=background.FINISH):
        logger.warning("No loop to deliver the notice %r", kw.get("title"))


def start() -> None:
    """Initialize notification system. Called at proxy startup after scheduler.start()."""
    _register_audience_invalidation()
    if config.SCHEDULER_MODE == "standalone":
        logger.info(
            "Notification manager started "
            "(scheduling handled by standalone scheduler)"
        )
        return

    from services.scheduler import scheduler as sched_module
    global _scheduler_ref
    _scheduler_ref = sched_module.get_scheduler()

    # DB tables initialized in startup.py via pg_schema.migrate_database()

    # Schedule all enabled notifications
    _schedule_all_notifications()

    logger.info("Notification manager started")


def _schedule_all_notifications() -> None:
    """Register all enabled notifications with APScheduler."""
    if not _scheduler_ref:
        logger.warning("Scheduler not available, skipping notification scheduling")
        return

    notifications = notification_store.list_notifications(enabled_only=True)
    scheduled = 0
    for n in notifications:
        if _register_notification(n):
            scheduled += 1

    if scheduled:
        logger.info("Scheduled %s notifications", scheduled)


def _register_notification(notif: dict) -> bool:
    """Register a single notification with APScheduler. Returns True if registered."""
    if not _scheduler_ref:
        return False

    from apscheduler.triggers.date import DateTrigger

    from services.scheduler import scheduler_triggers

    job_id = f"notif_{notif['id']}"
    ntype = notif.get("notification_type", "one_time")

    # Resolve the row's TZ — user_tz (browser-snapshotted at create) overrides
    # platform default. Invalid IANA → fall back to platform silently.
    tz_name = notif.get("user_tz") or config.get_platform_timezone()
    try:
        notif_tz = zoneinfo.ZoneInfo(tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError):
        logger.warning("Invalid user_tz %r on notification %s; using platform TZ", tz_name, notif['id'])
        notif_tz = config.get_platform_tz()

    try:
        if ntype == "recurring" and notif.get("schedule"):
            trigger = scheduler_triggers.build_cron_trigger(notif["schedule"], notif_tz)
        elif ntype == "recurring" and notif.get("interval_seconds") is not None:
            # Anchor start_date at `created_at + interval_seconds`. Mirrors the
            # task-side anchor (see scheduler_triggers.build_interval_trigger).
            # Normalise a datetime created_at → ISO before handing to the helper.
            created_at = notif.get("created_at")
            if created_at is not None and not isinstance(created_at, str):
                created_at = created_at.isoformat()
            trigger = scheduler_triggers.build_interval_trigger(
                notif["interval_seconds"], created_at, notif_tz,
            )
        elif ntype == "one_time" and notif.get("run_at"):
            run_date = datetime.fromisoformat(notif["run_at"])
            if run_date.tzinfo is None:
                # Naive datetimes are assumed to be in the row's TZ (user_tz
                # snapshot or platform fallback). Agents write local time.
                run_date = run_date.replace(tzinfo=notif_tz)
            if run_date < datetime.now(run_date.tzinfo):
                logger.debug("Skipping past notification: %s", notif['id'])
                return False
            trigger = DateTrigger(run_date=run_date)
        else:
            # Immediate or no schedule — don't register with scheduler
            return False

        _scheduler_ref.add_job(
            _fire_scheduled_notification,
            trigger=trigger,
            args=[notif["id"]],
            id=job_id,
            name=f"notif: {notif.get('title', notif['id'])}",
            misfire_grace_time=300,
            coalesce=True,
            replace_existing=True,
        )
        return True
    except Exception as e:  # noqa: BLE001  # one notification's registration: a bad row must not stop the load
        logger.warning("Failed to schedule notification %s: %s", notif['id'], e)
        return False


def unregister_notification(notification_id: str) -> None:
    """Remove a notification from APScheduler."""
    if config.SCHEDULER_MODE == "standalone" or not _scheduler_ref:
        return
    job_id = f"notif_{notification_id}"
    with contextlib.suppress(Exception):  # job may not exist
        _scheduler_ref.remove_job(job_id)


async def _fire_scheduled_notification(notification_id: str) -> None:
    """APScheduler callback: fire a scheduled notification."""
    notif = await asyncio.to_thread(
        notification_store.get_notification, notification_id
    )
    if not notif or not notif.get("enabled"):
        return

    await fire_stored_notification(notif)


async def fire_stored_notification(notif: dict) -> list[dict]:
    """Fire a stored notification row. Its schedule and a person's Fire now
    send the same thing: its agent and its chat ride along, which give the
    row its button. An agent-scope row tells the users of the agent the rule
    reads (``automations.row_of``)."""
    row = automations.row_of(automations.NOTIFICATION, notif)
    return await fire_notification(
        title=notif["title"],
        body=notif["body"],
        severity=notif["severity"],
        scope=notif["scope"],
        target=row.agent or notif.get("target"),
        source=notif["source"],
        source_id=notif.get("source_id"),
        notification_id=notif["id"],
        agent_slug=notif.get("agent_slug"),
        chat_id=notif.get("chat_id"),
        audience=notif.get("audience"),
    )


def schedule_new_notification(notif: dict) -> bool:
    """Schedule a newly created notification. Called after API creates it."""
    if config.SCHEDULER_MODE == "standalone":
        return False  # Standalone scheduler picks it up via DB sync
    return _register_notification(notif)


async def pause_notification(notification_id: str) -> bool:
    """Set enabled=FALSE in DB and unregister from APScheduler (embedded mode).

    Returns True if the notification exists. Idempotent.
    Standalone mode picks up the change via DB sync (≤ SCHEDULER_SYNC_INTERVAL).
    Defence-in-depth: ``_fire_scheduled_notification`` already short-circuits
    on ``enabled=FALSE``, so a stale fire during the sync window is harmless.
    """
    ok = await asyncio.to_thread(
        notification_store.set_notification_enabled, notification_id, False,
    )
    if ok and config.SCHEDULER_MODE != "standalone":
        unregister_notification(notification_id)
    return ok


async def resume_notification(notification_id: str) -> bool:
    """Set enabled=TRUE in DB and re-register with APScheduler (embedded mode).

    Returns True if the notification exists. For one-time notifications whose
    ``run_at`` is in the past, ``_register_notification`` returns False — the
    row stays enabled but no job is scheduled. The user can press 'Fire Now'
    in the UI to fire manually.
    Standalone mode picks up the change via DB sync.
    """
    ok = await asyncio.to_thread(
        notification_store.set_notification_enabled, notification_id, True,
    )
    if not ok or config.SCHEDULER_MODE == "standalone":
        return ok
    notif = await asyncio.to_thread(
        notification_store.get_notification, notification_id,
    )
    if notif and notif.get("enabled"):
        _register_notification(notif)
    return ok


async def delete_notification(notification_id: str) -> bool:
    """Hard-delete: unregister from APScheduler then delete the DB row.

    Returns True if the row was deleted. Standalone mode picks up the row
    removal via DB sync; the cleanup loop drops the orphaned APScheduler job.
    """
    if config.SCHEDULER_MODE != "standalone":
        unregister_notification(notification_id)
    return await asyncio.to_thread(
        notification_store.delete_notification, notification_id,
    )


_NOTIF_TIMING_FIELDS = {"schedule", "run_at", "interval_seconds", "user_tz"}


async def update_notification(notification_id: str, fields: dict) -> tuple[bool, str | None]:
    """Apply a partial update + reschedule if timing changed.

    Validates cron / ISO datetime, normalises mutually exclusive timing
    fields, auto-derives ``notification_type`` (recurring when schedule is
    set, one_time when run_at is set), updates DB, then re-registers the
    APScheduler job in embedded mode.

    Returns ``(ok, error_message)``. ``error_message`` is non-empty when
    validation failed (caller maps to HTTP 400).
    """
    from services.scheduler import scheduler_triggers

    notif = await asyncio.to_thread(
        notification_store.get_notification, notification_id,
    )
    if not notif:
        return False, None  # caller maps to 404

    payload = dict(fields)

    # Validate user_tz first — drives naive run_at parsing below.
    edit_tz_name: str
    if "user_tz" in payload and payload["user_tz"] is not None:
        try:
            zoneinfo.ZoneInfo(payload["user_tz"])
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError) as e:
            logger.warning("Edit of notification %s refused, time zone %r: %s",
                           notification_id, payload["user_tz"], e)
            return False, "That time zone is not known. Use a name like Europe/Athens."
        edit_tz_name = payload["user_tz"]
    else:
        edit_tz_name = notif.get("user_tz") or config.get_platform_timezone()
    try:
        edit_tz = zoneinfo.ZoneInfo(edit_tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError):
        edit_tz = config.get_platform_tz()

    # Validate cron string against the post-edit TZ (build_cron_trigger, so
    # the standard-cron day-of-week remap validates too — never from_crontab)
    if "schedule" in payload and payload["schedule"] is not None:
        try:
            scheduler_triggers.build_cron_trigger(payload["schedule"], edit_tz)
        except (ValueError, TypeError, AttributeError) as e:
            logger.warning("Edit of notification %s refused, cron %r: %s",
                           notification_id, payload["schedule"], e)
            return False, "That schedule is not a valid cron line. Example: 0 9 * * 1."

    # Validate ISO datetime — naive interpreted in post-edit TZ (user_tz or
    # platform fallback). Aligns with _register_notification's behaviour.
    if "run_at" in payload and payload["run_at"] is not None:
        try:
            run_date = datetime.fromisoformat(payload["run_at"])
            if run_date.tzinfo is None:
                payload["run_at"] = run_date.replace(tzinfo=edit_tz).isoformat()
        except (ValueError, TypeError) as e:
            logger.warning("Edit of notification %s refused, run_at %r: %s",
                           notification_id, payload["run_at"], e)
            return False, "That time is not valid. Use a date and time like 2026-10-18T09:00."

    # Validate interval bounds when present (lazy import to keep this module
    # cheap to import for the standalone scheduler path).
    if "interval_seconds" in payload and payload["interval_seconds"] is not None:
        from services.scheduler.scheduler import _validate_interval_seconds
        err = _validate_interval_seconds(payload["interval_seconds"])
        if err:
            return False, err

    # Mutual exclusivity + auto-derive notification_type
    if payload.get("schedule"):
        payload["interval_seconds"] = None
        payload["run_at"] = None
        payload["notification_type"] = "recurring"
    elif payload.get("interval_seconds"):
        payload["schedule"] = None
        payload["run_at"] = None
        payload["notification_type"] = "recurring"
    elif payload.get("run_at"):
        payload["schedule"] = None
        payload["interval_seconds"] = None
        payload["notification_type"] = "one_time"

    timing_changed = any(k in payload for k in _NOTIF_TIMING_FIELDS)

    ok = await asyncio.to_thread(
        notification_store.update_notification, notification_id, payload,
    )
    if not ok:
        return False, None

    # Re-register only when timing changed and we're in embedded mode.
    if timing_changed and config.SCHEDULER_MODE != "standalone":
        refreshed = await asyncio.to_thread(
            notification_store.get_notification, notification_id,
        )
        if refreshed and refreshed.get("enabled"):
            unregister_notification(notification_id)
            _register_notification(refreshed)
    return True, None
