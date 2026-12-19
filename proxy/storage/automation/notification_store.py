"""PostgreSQL-backed notification store.

All functions are synchronous (called via asyncio.to_thread from async code).
"""

import uuid
from datetime import datetime, timezone
from typing import Any

import psycopg

import config
from auth import roles
from storage.pg import get_conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Notification definitions ---


def create_notification(
    title: str,
    body: str,
    severity: str = "info",
    scope: str = "user",
    target: str | None = None,
    source: str = "mcp",
    source_id: str | None = None,
    notification_type: str = "one_time",
    schedule: str | None = None,
    run_at: str | None = None,
    interval_seconds: int | None = None,
    created_by: str | None = None,
    notification_id: str | None = None,
    agent_slug: str | None = None,
    chat_id: str | None = None,
    user_tz: str | None = None,
    community_template: str | None = None,
    community_template_item_slug: str | None = None,
    audience: str = roles.VIEWER,
) -> dict:
    """Create a notification definition. Returns the full row as dict.
    ``audience`` is an agent-scope row's lowest per-agent role told (every
    member by default; a task run's send carries its task's).

    ``community_template`` + ``community_template_item_slug`` are populated
    when the row is seeded by the community-agents installer. The
    partial unique indexes on those columns make re-seeding idempotent.
    """
    nid = notification_id or str(uuid.uuid4())
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO notifications
               (id, title, body, severity, scope, target, source, source_id,
                notification_type, schedule, run_at, interval_seconds,
                created_by, created_at, enabled, agent_slug, chat_id, user_tz,
                community_template, community_template_item_slug, audience)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO UPDATE SET
                title=EXCLUDED.title, body=EXCLUDED.body, severity=EXCLUDED.severity,
                scope=EXCLUDED.scope, target=EXCLUDED.target, source=EXCLUDED.source,
                source_id=EXCLUDED.source_id, notification_type=EXCLUDED.notification_type,
                schedule=EXCLUDED.schedule, run_at=EXCLUDED.run_at,
                interval_seconds=EXCLUDED.interval_seconds,
                created_by=EXCLUDED.created_by, enabled=EXCLUDED.enabled,
                agent_slug=EXCLUDED.agent_slug, chat_id=EXCLUDED.chat_id,
                user_tz=EXCLUDED.user_tz,
                community_template=EXCLUDED.community_template,
                community_template_item_slug=EXCLUDED.community_template_item_slug,
                audience=EXCLUDED.audience""",
            (nid, title, body, severity, scope, target, source, source_id,
             notification_type, schedule, run_at, interval_seconds,
             created_by, now, agent_slug, chat_id, user_tz,
             community_template, community_template_item_slug, audience or roles.VIEWER),
        )
        row = conn.execute("SELECT * FROM notifications WHERE id=%s", (nid,)).fetchone()
        return dict(row)


def transfer_agent_scope(conn: psycopg.Connection, agent: str, from_sub: str, to_sub: str, now: str) -> list[dict]:
    """Inside the caller's transaction: the person's agent-scope scheduled
    notifications on ``agent`` change hands. Returns the rows moved."""
    rows = conn.execute(
        """UPDATE notifications
           SET created_by=%s, transferred_from=COALESCE(NULLIF(transferred_from, ''), created_by),
               transferred_at=%s
           WHERE agent_slug=%s AND scope='agent' AND created_by=%s
           RETURNING id, title""",
        (to_sub, now, agent, from_sub),
    ).fetchall()
    return [dict(r) for r in rows]


def get_notification(notification_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM notifications WHERE id=%s", (notification_id,)
        ).fetchone()
        return dict(row) if row else None


def list_notifications(
    scope: str | None = None,
    target: str | None = None,
    source: str | None = None,
    enabled_only: bool = False,
) -> list[dict]:
    conditions: list[str] = []
    params: list[Any] = []
    if scope:
        conditions.append("scope=%s")
        params.append(scope)
    if target:
        conditions.append("target=%s")
        params.append(target)
    if source:
        conditions.append("source=%s")
        params.append(source)
    if enabled_only:
        conditions.append("enabled=TRUE")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM notifications {where} ORDER BY created_at DESC",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def set_notification_enabled(notification_id: str, enabled: bool) -> bool:
    """Flip the enabled flag. Returns True if the row exists."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notifications SET enabled=%s WHERE id=%s",
            (enabled, notification_id),
        )
        return cur.rowcount > 0


# Columns the edit_notification API and MCP tool may touch. Identity (id,
# scope, target, source, created_by, agent_slug, chat_id) is fixed at
# creation. notification_type may flip between one_time and recurring as
# part of a mode switch.
_EDITABLE_NOTIF_COLUMNS = {
    "title",
    "body",
    "severity",
    "schedule",
    "run_at",
    "interval_seconds",  # recurring every N seconds — mutually exclusive with schedule/run_at
    "notification_type",
    "user_tz",  # IANA timezone snapshot — change forces re-register with new trigger TZ
}


def update_notification(notification_id: str, fields: dict) -> bool:
    """Apply a partial update to a notifications row.

    Only columns in ``_EDITABLE_NOTIF_COLUMNS`` are accepted. Pass ``None``
    for a column to set it to NULL (used to clear the opposing timing field
    on mode switch).

    Returns True if the row exists and was updated.
    """
    safe = {k: v for k, v in fields.items() if k in _EDITABLE_NOTIF_COLUMNS}
    if not safe:
        return False
    set_clause = ", ".join(f"{k}=%s" for k in safe.keys())
    params = list(safe.values()) + [notification_id]
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE notifications SET {set_clause} WHERE id=%s",
            params,
        )
        return cur.rowcount > 0


def delete_notification(notification_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM notifications WHERE id=%s", (notification_id,)
        )
        return cur.rowcount > 0


def update_notification_fired(notification_id: str) -> None:
    """Increment fired_count and set last_fired_at."""
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE notifications
               SET fired_count = fired_count + 1, last_fired_at = %s
               WHERE id = %s""",
            (now, notification_id),
        )


# --- Delivery records (the inbox) ---


def create_delivery(
    user_sub: str,
    title: str,
    body: str,
    severity: str,
    scope: str,
    source: str,
    notification_id: str | None = None,
    agent_slug: str | None = None,
    chat_id: str | None = None,
    href: str = "",
) -> dict:
    """Create a delivery record for a specific user. Returns the full row.
    ``href`` is a dashboard path the row opens instead of the agent/chat
    deep link (a shared app, a shared chat)."""
    did = str(uuid.uuid4())
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO notification_deliveries
               (id, notification_id, user_sub, title, body, severity, scope,
                source, delivered_at, agent_slug, chat_id, href)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (did, notification_id, user_sub, title, body, severity, scope,
             source, now, agent_slug, chat_id, href or ""),
        )
        row = conn.execute(
            "SELECT * FROM notification_deliveries WHERE id=%s", (did,)
        ).fetchone()
        return dict(row)


# A delivery that tells of the work of an agent its person has no place on
# (a chat's or a run's notice of that agent) is not shown, nor counted
# (``visibility.holds_place``, read in the query): an admin holds every
# agent, and a row with no agent, or whose agent is gone, stays. A notice
# that reached the person for another reason stays whichever agent sent it:
# one to everybody or to the admins (its scope), a share's or an app's (its
# source). Added to the agent again, the person sees the rows again.
_ON_A_HELD_AGENT = (
    "(COALESCE(d.agent_slug, '') = '' "
    "OR d.scope IN ('global', 'admin') "
    "OR d.source IN ('share', 'app') "
    "OR NOT EXISTS (SELECT 1 FROM agents a WHERE a.slug = d.agent_slug) "
    "OR EXISTS (SELECT 1 FROM user_agents ua WHERE ua.sub = d.user_sub AND ua.agent = d.agent_slug) "
    "OR EXISTS (SELECT 1 FROM users u WHERE u.sub = d.user_sub AND u.role = %s))"
)


def get_unread_count(user_sub: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM notification_deliveries d "
            f"WHERE d.user_sub=%s AND d.read=FALSE AND d.dismissed=FALSE AND {_ON_A_HELD_AGENT}",
            (user_sub, roles.ADMIN),
        ).fetchone()
        return row["cnt"] if row else 0


def list_deliveries(
    user_sub: str,
    limit: int = 50,
    offset: int = 0,
    include_dismissed: bool = False,
) -> list[dict]:
    conditions = ["d.user_sub=%s", _ON_A_HELD_AGENT]
    params: list[Any] = [user_sub, roles.ADMIN]
    if not include_dismissed:
        conditions.append("d.dismissed=FALSE")
    where = f"WHERE {' AND '.join(conditions)}"
    params += [limit, offset]
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT d.* FROM notification_deliveries d {where} "
            f"ORDER BY d.delivered_at DESC LIMIT %s OFFSET %s",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def mark_read(delivery_id: str, user_sub: str) -> bool:
    now = _now()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notification_deliveries SET read=TRUE, read_at=%s "
            "WHERE id=%s AND user_sub=%s",
            (now, delivery_id, user_sub),
        )
        return cur.rowcount > 0


def mark_all_read(user_sub: str) -> int:
    now = _now()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notification_deliveries SET read=TRUE, read_at=%s "
            "WHERE user_sub=%s AND read=FALSE",
            (now, user_sub),
        )
        return cur.rowcount


def dismiss(delivery_id: str, user_sub: str) -> bool:
    now = _now()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notification_deliveries SET dismissed=TRUE, dismissed_at=%s "
            "WHERE id=%s AND user_sub=%s",
            (now, delivery_id, user_sub),
        )
        return cur.rowcount > 0


def dismiss_all(user_sub: str) -> int:
    now = _now()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notification_deliveries SET dismissed=TRUE, dismissed_at=%s "
            "WHERE user_sub=%s AND dismissed=FALSE",
            (now, user_sub),
        )
        return cur.rowcount


# --- Push subscriptions ---


def save_push_subscription(
    user_sub: str,
    platform: str,
    subscription_data: str,
    sign_in_id: str = "",
) -> dict:
    """Save or update a push subscription. Returns the row. A token
    registered again takes the platform it now names (a token stored under
    the wrong app platform reached no phone) and the sign-in that registered
    it now."""
    now = _now()
    with get_conn() as conn:
        # Check for existing
        existing = conn.execute(
            "SELECT id FROM push_subscriptions "
            "WHERE user_sub=%s AND subscription_data=%s",
            (user_sub, subscription_data),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE push_subscriptions SET platform=%s, updated_at=%s, sign_in_id=%s WHERE id=%s",
                (platform, now, sign_in_id, existing["id"]),
            )
            row = conn.execute(
                "SELECT * FROM push_subscriptions WHERE id=%s",
                (existing["id"],),
            ).fetchone()
            return dict(row)
        sid = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO push_subscriptions
               (id, user_sub, platform, subscription_data, created_at, updated_at, sign_in_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (sid, user_sub, platform, subscription_data, now, now, sign_in_id),
        )
        row = conn.execute(
            "SELECT * FROM push_subscriptions WHERE id=%s", (sid,)
        ).fetchone()
        return dict(row)


def get_push_subscriptions(user_sub: str) -> list[dict]:
    """The person's push registrations. On a hosted install a person with no
    seat on the plan gets none; the registrations are kept for the seat."""
    with get_conn() as conn:
        if config.OTODOCK_CLOUD:
            rows = conn.execute(
                "SELECT * FROM push_subscriptions WHERE user_sub=%s AND NOT EXISTS "
                "(SELECT 1 FROM users WHERE sub=%s AND seat_locked_at IS NOT NULL) ORDER BY created_at",
                (user_sub, user_sub),
            ).fetchall()
            return [dict(r) for r in rows]
        rows = conn.execute(
            "SELECT * FROM push_subscriptions WHERE user_sub=%s ORDER BY created_at",
            (user_sub,),
        ).fetchall()
        return [dict(r) for r in rows]


def delete_push_subscription(subscription_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM push_subscriptions WHERE id=%s", (subscription_id,)
        )
        return cur.rowcount > 0


def delete_push_subscriptions_of(user_sub: str, *, sign_in_ids: list[str] | None = None,
                                 keep_sign_in: str | None = None, conn=None) -> int:
    """The person's push registrations that ended sign-ins made: every one
    (a sign-out everywhere), the ones ``sign_in_ids`` made (a device's own
    sign-out), or every one but those ``keep_sign_in`` made ("Sign out
    everywhere else": a registration no sign-in is known for goes too). A
    device registers again at its next launch. On ``conn`` the caller
    commits. Returns how many went."""
    sql = "DELETE FROM push_subscriptions WHERE user_sub=%s"
    params: list[object] = [user_sub]
    if sign_in_ids is not None:
        sql += " AND sign_in_id <> '' AND sign_in_id = ANY(%s)"
        params.append(list(sign_in_ids))
    elif keep_sign_in is not None:
        sql += " AND (sign_in_id = '' OR sign_in_id <> %s)"
        params.append(keep_sign_in)
    if conn is not None:
        return conn.execute(sql, params).rowcount
    with get_conn() as own:
        cur = own.execute(sql, params)
        return cur.rowcount


def delete_push_subscription_by_data(
    subscription_data: str, user_sub: str | None = None,
) -> bool:
    """Delete a push subscription by its endpoint/token data.

    Pass ``user_sub`` for USER-initiated deletes (the unsubscribe endpoint): the
    delete is then scoped to that owner, so one user cannot unsubscribe another
    user's device by submitting its (observable) endpoint data. Omit it ONLY for
    trusted INTERNAL cleanup (push provider reported the endpoint dead — 410/404
    / token_invalid), where the exact subscription_data is already known-dead.
    """
    with get_conn() as conn:
        if user_sub is None:
            cur = conn.execute(
                "DELETE FROM push_subscriptions WHERE subscription_data=%s",
                (subscription_data,),
            )
        else:
            cur = conn.execute(
                "DELETE FROM push_subscriptions "
                "WHERE subscription_data=%s AND user_sub=%s",
                (subscription_data, user_sub),
            )
        return cur.rowcount > 0


def resolve_username_to_sub(username: str) -> str | None:
    """Resolve a username to the user's sub — the ``username`` column (the
    slug minted once at first login), falling
    back to the display name, which is what these lookups matched until
    2026-09-19 (an address or a notification target written with the
    display name keeps working). Returns the input unchanged when it
    already looks like a sub (a long string).
    """
    if not username:
        return None
    # If it's already a long hex-like string, assume it's a sub
    if len(username) > 30:
        return username
    with get_conn() as conn:
        row = conn.execute(
            "SELECT sub FROM users WHERE LOWER(username) = LOWER(%s)", (username,)
        ).fetchone()
        if row:
            return row["sub"]
        row = conn.execute(
            "SELECT sub FROM users WHERE LOWER(name) = LOWER(%s)", (username,)
        ).fetchone()
        return row["sub"] if row else None


def resolve_username_candidates(username: str) -> list[str]:
    """Every sub a webhook address segment may name: the ``username`` match
    first, then the display-name matches (what addresses were written with
    until 2026-09-19), de-duplicated. A segment that already looks like a
    sub is its own only candidate. The caller keeps the one its key proves."""
    if not username:
        return []
    if len(username) > 30:
        return [username]
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sub FROM users WHERE LOWER(username) = LOWER(%s) "
            "UNION ALL SELECT sub FROM users WHERE LOWER(name) = LOWER(%s)",
            (username, username),
        ).fetchall()
    return list(dict.fromkeys(r["sub"] for r in rows))


def resolve_sub_to_username(sub: str) -> str | None:
    """Resolve a user sub to the user's username (the slug), the display
    name only for a row that never got one. What a user-scoped webhook
    address carries."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT username, name FROM users WHERE sub=%s", (sub,)
        ).fetchone()
        return (row["username"] or row["name"]) if row else None


def resolve_subs_to_usernames(subs: list[str]) -> dict[str, str]:
    """``resolve_sub_to_username`` for many subs in one query: ``{sub:
    username}`` for the rows that exist (the display name only for a row
    that never got one). An empty list answers ``{}`` with no query."""
    ids = list(dict.fromkeys(s for s in subs if s))
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sub, username, name FROM users WHERE sub = ANY(%s)", (ids,),
        ).fetchall()
    return {r["sub"]: (r["username"] or r["name"]) for r in rows if (r["username"] or r["name"])}


def resolve_sub_to_display_name(sub: str) -> str | None:
    """The name a listing prints for a user: the self-service display name
    (``users.display_name``, what ``PUT /v1/users/me/profile`` writes), else
    the auth provider's ``users.name``, else the username — the rule
    ``api/events/subscriptions.py::_decorate_creators`` applies."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT display_name, name, username FROM users WHERE sub=%s", (sub,)
        ).fetchone()
        return (row["display_name"] or row["name"] or row["username"]) if row else None


def resolve_subs_to_display_names(subs: list[str]) -> dict[str, str]:
    """``resolve_sub_to_display_name`` for many subs in one query: ``{sub:
    name}`` for the users that exist and resolve to a non-empty name (the
    same ``display_name``, ``name``, ``username`` order); a sub with no row
    or no name is absent, so ``names.get(sub) or fallback`` reads as the
    per-row call did. An empty list answers ``{}`` with no query."""
    ids = list(dict.fromkeys(s for s in subs if s))
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sub, display_name, name, username FROM users WHERE sub = ANY(%s)",
            (ids,),
        ).fetchall()
    out: dict[str, str] = {}
    for r in rows:
        name = r["display_name"] or r["name"] or r["username"]
        if name:
            out[r["sub"]] = name
    return out


def get_all_user_subs() -> list[str]:
    """Get all user sub IDs from the users table."""
    with get_conn() as conn:
        rows = conn.execute("SELECT sub FROM users").fetchall()
        return [r["sub"] for r in rows]


def get_admin_user_subs() -> list[str]:
    """Get user sub IDs of platform admins (notification scope 'admin')."""
    with get_conn() as conn:
        rows = conn.execute("SELECT sub FROM users WHERE role='admin'").fetchall()
        return [r["sub"] for r in rows]


def get_agent_members(agent: str) -> list[tuple[str, str]]:
    """``(sub, role)`` of every user assigned to ``agent`` and every platform
    admin (``admin`` whatever their row says), one pair per person: the
    audience the per-agent role floors filter (``roles.meets_floor``)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT sub, agent_role AS role FROM user_agents WHERE agent=%s
               UNION ALL
               SELECT sub, %s AS role FROM users WHERE role=%s""",
            (agent, roles.ADMIN, roles.ADMIN),
        ).fetchall()
    members: dict[str, str] = {}
    for r in rows:
        if roles.is_admin(r["role"]) or r["sub"] not in members:
            members[r["sub"]] = r["role"]
    return list(members.items())


def get_agent_user_subs(agent: str) -> list[str]:
    """Get all user sub IDs assigned to a specific agent."""
    with get_conn() as conn:
        # Include admins (they have access to all agents)
        rows = conn.execute(
            """SELECT DISTINCT sub FROM (
                   SELECT sub FROM user_agents WHERE agent=%s
                   UNION
                   SELECT sub FROM users WHERE role='admin'
               ) t""",
            (agent,),
        ).fetchall()
        return [r["sub"] for r in rows]
