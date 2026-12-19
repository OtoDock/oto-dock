"""Execution layer subscription storage.

CRUD operations for the execution_layer_subscriptions and
execution_layer_models tables.  Credentials are Fernet-encrypted
using the same key as credential_store.py.

All functions are synchronous (called via asyncio.to_thread).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from storage.billing import subscription_status
from storage.identity.credential_store import _decrypt, _encrypt
from storage.pg import get_conn

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SubscriptionExists(Exception):
    """A row with the same (layer, provider, auth_type, owner, email) exists:
    a second API key on one engine for one owner, or a reconnect of an
    account already there. The endpoints answer 409."""


def reset_active_sessions() -> int:
    """Reset all active_sessions counters to 0 on startup.

    The in-memory session tracking is lost on restart, so the DB counters
    become stale. This should be called once during proxy startup.
    Returns the number of subscriptions that were reset.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE execution_layer_subscriptions
               SET active_sessions = 0, updated_at = %s
               WHERE active_sessions > 0""",
            (_now(),),
        )
        conn.commit()
        count = cur.rowcount
        if count:
            logger.info("Startup: reset active_sessions on %s subscription(s)", count)
        return count


# ---------------------------------------------------------------------------
# Subscriptions CRUD
# ---------------------------------------------------------------------------

def list_subscriptions(
    layer: str | None = None,
    owner_sub: str | None = None,
    *,
    use_personal: bool | None = None,
    contribute_platform: bool | None = None,
    include_disabled: bool = False,
) -> list[dict]:
    """List subscriptions with optional filters.

    `owner_sub` / `use_personal` / `contribute_platform` replace the old binary
    `owner_type`. For credential acquisition use the higher-level `list_personal`
    / `list_platform_pool` helpers — they apply the active-only + owner-is-admin
    rules that the resolver depends on.
    """
    with get_conn() as conn:
        sql = "SELECT * FROM execution_layer_subscriptions WHERE 1=1"
        params: list = []
        if layer:
            sql += " AND layer = %s"
            params.append(layer)
        if owner_sub is not None:
            sql += " AND owner_sub = %s"
            params.append(owner_sub)
        if use_personal is not None:
            sql += " AND use_personal = %s"
            params.append(use_personal)
        if contribute_platform is not None:
            sql += " AND contribute_platform = %s"
            params.append(contribute_platform)
        if not include_disabled:
            sql += " AND status != %s"
            params.append(subscription_status.DISABLED)
        sql += " ORDER BY active_sessions ASC, created_at, id"
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def list_platform_pool(layer: str | None = None, provider: str | None = None) -> list[dict]:
    """Subscriptions feeding the platform/agent pool.

    A row qualifies iff ``contribute_platform=TRUE``, ``status='active'``, and it
    is owned by a *current admin* (or is owner-less platform infra such as the
    hosted relay, ``owner_sub=''``). The owner-is-admin check is a SQL JOIN so it
    is atomic and applies to EVERY reader — the resolver and the direct-reading
    title/phone helpers alike — meaning a demoted admin's subscriptions stop
    feeding the pool immediately, before any clear-on-demotion cleanup runs.
    """
    with get_conn() as conn:
        sql = (
            "SELECT s.* FROM execution_layer_subscriptions s "
            "LEFT JOIN users u ON s.owner_sub = u.sub "
            "WHERE s.contribute_platform = TRUE AND s.status = %s "
            "AND (s.owner_sub = '' OR u.role = 'admin')"
        )
        params: list = [subscription_status.ACTIVE]
        if layer:
            sql += " AND s.layer = %s"
            params.append(layer)
        if provider:
            sql += " AND s.provider = %s"
            params.append(provider)
        sql += " ORDER BY s.active_sessions ASC, s.created_at, s.id"
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def list_personal(
    layer: str | None, owner_sub: str, provider: str | None = None,
    *, any_status: bool = False,
) -> list[dict]:
    """A user's own usable accounts: owner_sub matches, use_personal=TRUE, active.

    ``any_status=True`` drops the active-only filter (still owner + personal) —
    for classifiers that must SEE a dead row to explain it (an expired own
    account is invisible to the default read, which is exactly why the block
    reason used to misreport). Credential acquisition must never pass it.

    Returns [] for a falsy owner_sub so a blank/None sub can never match the
    ``owner_sub=''`` platform-infra rows.
    """
    if not owner_sub:
        return []
    with get_conn() as conn:
        sql = (
            "SELECT * FROM execution_layer_subscriptions "
            "WHERE owner_sub = %s AND use_personal = TRUE"
        )
        params: list = [owner_sub]
        if not any_status:
            sql += " AND status = %s"
            params.append(subscription_status.ACTIVE)
        if layer:
            sql += " AND layer = %s"
            params.append(layer)
        if provider:
            sql += " AND provider = %s"
            params.append(provider)
        sql += " ORDER BY active_sessions ASC, created_at, id"
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def list_admin_managed(layer: str | None = None, *, include_disabled: bool = True) -> list[dict]:
    """Subscriptions an admin manages in the Execution Layers tab: those feeding the
    platform pool (``contribute_platform``) OR owner-less platform infra (the hosted
    relay + migrated shared keys, ``owner_sub=''``). Owner-less infra is shown even
    with ``contribute_platform`` off, so toggling 'Agent pool' on it can't make it
    vanish (it has no user-settings view to fall back to)."""
    with get_conn() as conn:
        sql = ("SELECT * FROM execution_layer_subscriptions "
               "WHERE (contribute_platform = TRUE OR owner_sub = '')")
        params: list = []
        if layer:
            sql += " AND layer = %s"
            params.append(layer)
        if not include_disabled:
            sql += " AND status != %s"
            params.append(subscription_status.DISABLED)
        sql += " ORDER BY active_sessions ASC, created_at, id"
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def get_subscription(sub_id: str) -> dict | None:
    """Get a single subscription by ID."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM execution_layer_subscriptions WHERE id = %s",
            (sub_id,),
        ).fetchone()
        return _row_to_dict(row) if row else None


def add_subscription(
    layer: str,
    provider: str,
    auth_type: str,
    owner_sub: str = "",
    use_personal: bool = True,
    contribute_platform: bool = False,
    label: str = "",
    credential_data: dict | None = None,
    oauth_email: str = "",
) -> dict:
    """Add a new subscription. Returns the created record.

    Invariant: owner-less rows (``owner_sub=''``) are platform infra (the hosted
    relay, shared keys with no personal owner) and are never personally usable —
    ``use_personal`` is forced FALSE for them.
    """
    if not owner_sub:
        use_personal = False
    sub_id = str(uuid.uuid4())
    now = _now()
    enc = _encrypt(json.dumps(credential_data or {}))

    from psycopg import errors as _pg_errors
    with get_conn() as conn:
        try:
            conn.execute(
                """INSERT INTO execution_layer_subscriptions
                   (id, layer, provider, auth_type, owner_sub, use_personal,
                    contribute_platform, label, credential_data_enc,
                    oauth_email, active_sessions, status, created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s)""",
                (sub_id, layer, provider, auth_type, owner_sub, use_personal,
                 contribute_platform, label, enc, oauth_email, subscription_status.ACTIVE, now, now),
            )
            conn.commit()
        except _pg_errors.UniqueViolation as e:
            conn.rollback()
            raise SubscriptionExists(
                f"a {auth_type} credential for {provider} on {layer} already exists"
            ) from e
        return get_subscription_unlocked(conn, sub_id)


def update_subscription(
    sub_id: str,
    **fields,
) -> dict | None:
    """Update subscription fields.

    Supports: label, status, use_personal, contribute_platform, oauth_email
    (the provider-reported account identity — stamped on reconnect so
    pre-identity rows converge).
    """
    allowed = {
        "label", "status", "use_personal", "contribute_platform", "oauth_email",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    status = updates.get("status")
    if status is not None and status not in subscription_status.STATUSES:
        raise ValueError(f"invalid subscription status: {status!r}")
    if not updates:
        return get_subscription(sub_id)

    now = _now()
    with get_conn() as conn:
        set_clauses = ", ".join(f"{k} = %s" for k in updates)
        values = list(updates.values())
        values.append(now)
        values.append(sub_id)
        conn.execute(
            f"UPDATE execution_layer_subscriptions SET {set_clauses}, updated_at = %s WHERE id = %s",
            values,
        )
        conn.commit()
        return get_subscription_unlocked(conn, sub_id)


def delete_subscription(sub_id: str) -> bool:
    """Delete a subscription. Returns True if deleted."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM execution_layer_subscriptions WHERE id = %s",
            (sub_id,),
        )
        conn.commit()
        return cur.rowcount > 0


def increment_active_sessions(sub_id: str) -> None:
    """Atomically increment active_sessions counter."""
    with get_conn() as conn:
        conn.execute(
            """UPDATE execution_layer_subscriptions
               SET active_sessions = active_sessions + 1, updated_at = %s
               WHERE id = %s""",
            (_now(), sub_id),
        )
        conn.commit()


def decrement_active_sessions(sub_id: str) -> None:
    """Atomically decrement active_sessions counter (floor 0)."""
    with get_conn() as conn:
        conn.execute(
            """UPDATE execution_layer_subscriptions
               SET active_sessions = GREATEST(0, active_sessions - 1), updated_at = %s
               WHERE id = %s""",
            (_now(), sub_id),
        )
        conn.commit()


def lower_active_sessions(sub_id: str, to: int) -> bool:
    """Set active_sessions to ``to`` only when it currently reads HIGHER
    (the pool's reconcile: a counter the live bindings do not back). Never
    raises the counter. Returns True when a row changed."""
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE execution_layer_subscriptions
               SET active_sessions = %s, updated_at = %s
               WHERE id = %s AND active_sessions > %s""",
            (max(0, to), _now(), sub_id, max(0, to)),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


def get_credential_data(sub_id: str) -> dict:
    """Decrypt and return the credential_data for a subscription."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT credential_data_enc FROM execution_layer_subscriptions WHERE id = %s",
            (sub_id,),
        ).fetchone()
        if not row or not row["credential_data_enc"]:
            return {}
        return json.loads(_decrypt(row["credential_data_enc"]))


def update_credential_data(sub_id: str, credential_data: dict) -> None:
    """Re-encrypt and update the credential_data for a subscription (e.g. after token refresh)."""
    enc = _encrypt(json.dumps(credential_data))
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE execution_layer_subscriptions SET credential_data_enc = %s, updated_at = %s WHERE id = %s",
            (enc, now, sub_id),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Local endpoints — one self-hosted server, listed once across the engines
# ---------------------------------------------------------------------------

def normalize_endpoint_url(url: str) -> str:
    """Canonical form for grouping sibling rows: trimmed, no trailing slash."""
    return (url or "").strip().rstrip("/")


def local_endpoint_group_key(provider: str, endpoint_url: str) -> str:
    digest = hashlib.sha256(normalize_endpoint_url(endpoint_url).encode()).hexdigest()[:12]
    return f"{provider}:{digest}"


def group_local_endpoint_rows(rows: list[tuple[dict, dict]]) -> list[dict]:
    """Fold ``(subscription row, decrypted credential blob)`` pairs into one
    entry per (provider, endpoint_url) carrying the per-layer sibling rows —
    the admin's shared "Local models" view. Subscription rows stay per layer
    in the schema; the grouping is the only link between siblings. Pure so
    it is testable without a database; ``list_local_endpoint_groups`` feeds
    it."""
    groups: dict[str, dict] = {}
    for row, creds in rows:
        url = normalize_endpoint_url(creds.get("endpoint_url", ""))
        key = local_endpoint_group_key(row["provider"], url)
        g = groups.setdefault(key, {
            "group": key, "provider": row["provider"], "endpoint_url": url,
            "label": "", "has_api_key": False, "engines": {},
        })
        if row.get("label") and not g["label"]:
            g["label"] = row["label"]
        g["has_api_key"] = g["has_api_key"] or bool(creds.get("api_key"))
        g["engines"][row["layer"]] = {
            "id": row["id"],
            "status": row.get("status", subscription_status.ACTIVE),
            "active_sessions": row.get("active_sessions", 0),
            "owner_sub": row.get("owner_sub", ""),
        }
    return list(groups.values())


def list_local_endpoint_groups() -> list[dict]:
    """Every ``local_endpoint`` row across the layers, grouped (admin only —
    the endpoint URL is decrypted; the key never leaves as more than a flag)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM execution_layer_subscriptions
               WHERE auth_type = 'local_endpoint'
               ORDER BY created_at, layer""",
        ).fetchall()
    pairs: list[tuple[dict, dict]] = []
    for r in rows:
        creds = json.loads(_decrypt(r["credential_data_enc"])) if r["credential_data_enc"] else {}
        pairs.append((dict(r), creds))
    return group_local_endpoint_rows(pairs)


def get_pool_stats(layer: str) -> dict:
    """Return pool utilization stats for a layer (contribute_platform subs)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT status, active_sessions
               FROM execution_layer_subscriptions
               WHERE layer = %s AND contribute_platform = TRUE""",
            (layer,),
        ).fetchall()
        total = len(rows)
        active_count = sum(1 for r in rows if r["active_sessions"] > 0)
        total_sessions = sum(r["active_sessions"] for r in rows)
        available = sum(1 for r in rows if r["status"] == subscription_status.ACTIVE)
        return {
            "total": total,
            "active": active_count,
            "total_sessions": total_sessions,
            "available": available,
        }


def upsert_session_binding(session_id: str, subscription_id: str, *,
                           layer: str = "", user_sub: str | None = None,
                           scope_key: str = "", model: str = "", bound_at: str | None = None) -> None:
    """Persist one session→subscription binding (mirror of the pool's
    in-memory map — see ``subscription_pool.bind_session``). ``user_sub`` is
    NULL when the spawn path didn't stamp the acquisition context; '' means
    agent-scope (the in-memory ctx map's exact distinction). ``model`` is NULL
    when the spawn did not name one. ``bound_at``: the bind's own instant (a
    restored binding keeps its), now when None."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO subscription_session_bindings
               (session_id, subscription_id, layer, user_sub, scope_key, bound_at, model)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (session_id) DO UPDATE SET
                   subscription_id = EXCLUDED.subscription_id,
                   layer = EXCLUDED.layer,
                   user_sub = EXCLUDED.user_sub,
                   scope_key = EXCLUDED.scope_key,
                   bound_at = EXCLUDED.bound_at,
                   model = EXCLUDED.model""",
            (session_id, subscription_id, layer, user_sub, scope_key, bound_at or _now(), model or None),
        )
        conn.commit()


def update_session_binding_sub(session_id: str, subscription_id: str) -> None:
    """Swap the persisted binding's subscription (a rotation/rebind landed)."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE subscription_session_bindings SET subscription_id=%s WHERE session_id=%s",
            (subscription_id, session_id),
        )
        conn.commit()


def delete_session_binding(session_id: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM subscription_session_bindings WHERE session_id=%s",
            (session_id,),
        )
        conn.commit()


def get_session_binding(session_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM subscription_session_bindings WHERE session_id=%s",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def get_scope_binding(scope_key: str) -> str | None:
    """The subscription id most recently bound in this credential scope — the
    persisted half of the pool's scope-sticky lookup (post-restart, when the
    in-memory map is empty but a surviving session may still hold the scope's
    credential file). Newest binding wins."""
    if not scope_key:
        return None
    with get_conn() as conn:
        row = conn.execute(
            """SELECT subscription_id FROM subscription_session_bindings
               WHERE scope_key=%s ORDER BY bound_at DESC LIMIT 1""",
            (scope_key,),
        ).fetchone()
        return row["subscription_id"] if row else None


def list_scope_bindings(scope_key: str) -> list[dict]:
    """All persisted bindings for a credential scope, newest first. The pool's
    sticky lookup liveness-checks each row against the live session registries
    (deleting ghosts from un-clean kills) instead of trusting the single newest
    row blindly — a crash leftover otherwise pins the scope to one account for
    the full startup-prune TTL (see ``subscription_pool._sticky_subscription_id``)."""
    if not scope_key:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT session_id, subscription_id, bound_at
               FROM subscription_session_bindings
               WHERE scope_key=%s ORDER BY bound_at DESC""",
            (scope_key,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_binding_session_ids(subscription_id: str) -> list[str]:
    """Session ids with a persisted binding to ``subscription_id`` — the
    pool's live count reads them during the post-boot grace window, when a
    surviving satellite session is not yet back in the in-memory maps."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT session_id FROM subscription_session_bindings WHERE subscription_id=%s",
            (subscription_id,),
        ).fetchall()
        return [r["session_id"] for r in rows]


def list_persisted_binding_sub_ids() -> set[str]:
    """Distinct subscription ids with ANY persisted session binding. The
    proactive unbound-row refresh treats these as bound: after a restart the
    in-memory maps are empty until surviving sessions re-announce, and
    refreshing a row that still feeds a live-but-unannounced session would
    rotate a token the fan-out has no target for."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT subscription_id FROM subscription_session_bindings",
        ).fetchall()
        return {r["subscription_id"] for r in rows}


def prune_stale_session_bindings(days: int = 7) -> int:
    """Delete bindings older than ``days`` — crash leftovers whose release
    never ran. Bounded staleness keeps an orphaned row from pinning a scope's
    sticky selection (or mis-attributing usage) forever. Returns rows deleted;
    called once at proxy startup."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM subscription_session_bindings WHERE bound_at < %s",
            (cutoff,),
        )
        deleted = cur.rowcount or 0
        conn.commit()
        return deleted


def prune_orphan_session_bindings() -> int:
    """Delete bindings whose subscription no longer exists — left behind
    when a subscription was deleted (or auto-expired and replaced) while a
    session bound to it was still alive, or died without releasing. Such a
    row can only mislead: the post-restart sticky read and the re-adopt
    restore would bind a session to nothing, and usage would attribute to
    a ghost. Returns rows deleted; called once at proxy startup."""
    with get_conn() as conn:
        cur = conn.execute(
            """DELETE FROM subscription_session_bindings b
               WHERE NOT EXISTS (
                   SELECT 1 FROM execution_layer_subscriptions s
                   WHERE s.id = b.subscription_id
               )""",
        )
        deleted = cur.rowcount or 0
        conn.commit()
        return deleted


def save_rest(account_id: str, scope: str, until_at: float, rested_at: float,
              window_key: str, hard: bool) -> None:
    """Persist one usage-limit rest (mirror of the pool's rest structures,
    see ``subscription_pool.load_rests``). ``scope`` '' is the account-wide
    rest, else the model scope key; the times are unix seconds."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO subscription_rests
               (account_id, scope, until_at, rested_at, window_key, hard)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (account_id, scope) DO UPDATE SET
                   until_at = EXCLUDED.until_at,
                   rested_at = EXCLUDED.rested_at,
                   window_key = EXCLUDED.window_key,
                   hard = EXCLUDED.hard""",
            (account_id, scope, until_at, rested_at, window_key, hard),
        )
        conn.commit()


def clear_rest(account_id: str, scope: str | None = None) -> None:
    """Delete one rest of the account ('' the account-wide one, else a model
    scope's), or every rest of it when ``scope`` is None."""
    with get_conn() as conn:
        if scope is None:
            conn.execute("DELETE FROM subscription_rests WHERE account_id=%s", (account_id,))
        else:
            conn.execute(
                "DELETE FROM subscription_rests WHERE account_id=%s AND scope=%s",
                (account_id, scope),
            )
        conn.commit()


def load_rests(now: float) -> list[dict]:
    """The rests still running at ``now`` (unix seconds), after deleting the
    rows that ended and the rows of accounts that no longer exist (no
    foreign key holds them). Called once at proxy startup."""
    with get_conn() as conn:
        conn.execute(
            """DELETE FROM subscription_rests r
               WHERE r.until_at <= %s OR NOT EXISTS (
                   SELECT 1 FROM execution_layer_subscriptions s
                   WHERE s.id = r.account_id
               )""",
            (now,),
        )
        rows = conn.execute(
            """SELECT account_id, scope, until_at, rested_at, window_key, hard
               FROM subscription_rests ORDER BY account_id, scope""",
        ).fetchall()
        conn.commit()
        return [dict(r) for r in rows]


def consumption_of(sub_ids: list[str], since_short: str, since_long: str) -> dict[str, tuple[float, float]]:
    """``get_subscription_consumption`` over two windows for many accounts in
    one query: ``{id: (since_short, since_long)}``, 0.0 for an account with
    none. The lists of accounts read it (``pool_select.display_order``)."""
    if not sub_ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT source_key,
                      COALESCE(SUM(cost_usd) FILTER (WHERE created_at >= %s), 0) AS short,
                      COALESCE(SUM(cost_usd), 0) AS long
               FROM usage_records
               WHERE source_key = ANY(%s) AND created_at >= %s
               GROUP BY source_key""",
            (since_short, list(sub_ids), since_long),
        ).fetchall()
    out = {i: (0.0, 0.0) for i in sub_ids}
    for r in rows:
        out[r["source_key"]] = (float(r["short"]), float(r["long"]))
    return out


def get_subscription_consumption(sub_id: str, since: str) -> float:
    """Total cost_usd attributed to a subscription since an ISO timestamp.

    Powers the pool's least-consumed (headroom) routing. ``usage_records.source_key``
    carries the subscription id at record time (``stream_pump._record_usage``
    headless; ``transcript_tool_events.record_batch_usage`` interactive).
    """
    with get_conn() as conn:
        row = conn.execute(
            """SELECT COALESCE(SUM(cost_usd), 0) AS total
               FROM usage_records
               WHERE source_key = %s AND created_at >= %s""",
            (sub_id, since),
        ).fetchone()
        return float(row["total"]) if row else 0.0


def get_pool_consumption(
    sub_ids: list[str], since: str, *, scope: str, user_sub: str | None = None,
) -> float:
    """Total cost_usd recorded on a set of subscriptions since an ISO instant,
    in one usage bucket: ``scope='agent'`` is the platform pool's spend,
    ``scope='user'`` with ``user_sub`` one user's spend on their own accounts
    (rows are stamped with the payer)."""
    ids = [s for s in sub_ids if s]
    if not ids:
        return 0.0
    sql = (
        "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM usage_records"
        " WHERE source_key = ANY(%s) AND created_at >= %s AND scope = %s"
    )
    params: list = [ids, since, scope]
    if user_sub is not None:
        sql += " AND user_sub = %s"
        params.append(user_sub)
    with get_conn() as conn:
        row = conn.execute(sql, params).fetchone()
        return float(row["total"]) if row else 0.0


# ---------------------------------------------------------------------------
# Pool caps (schema: subscription_pool_caps) — read and evaluated by
# services/billing/pool_caps.py.
# ---------------------------------------------------------------------------

_CAP_FIELDS = ("week_pct", "day_pct", "week_usd", "day_usd")


def get_pool_cap(scope: str, target: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT scope, target, week_pct, day_pct, week_usd, day_usd,
                      on_reached, updated_at, updated_by
               FROM subscription_pool_caps WHERE scope = %s AND target = %s""",
            (scope, target),
        ).fetchone()
        return dict(row) if row else None


def upsert_pool_cap(
    scope: str, target: str, *, week_pct: float | None, day_pct: float | None,
    week_usd: float | None, day_usd: float | None, on_reached: str,
    updated_by: str,
) -> dict:
    """Replace the pool's cap row (every field is written; None clears it).
    A row with no field set is deleted rather than kept empty."""
    if all(v is None for v in (week_pct, day_pct, week_usd, day_usd)):
        delete_pool_cap(scope, target)
        return {"scope": scope, "target": target, "on_reached": on_reached,
                **{f: None for f in _CAP_FIELDS}}
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO subscription_pool_caps
               (scope, target, week_pct, day_pct, week_usd, day_usd,
                on_reached, updated_at, updated_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (scope, target) DO UPDATE SET
                   week_pct = EXCLUDED.week_pct, day_pct = EXCLUDED.day_pct,
                   week_usd = EXCLUDED.week_usd, day_usd = EXCLUDED.day_usd,
                   on_reached = EXCLUDED.on_reached,
                   updated_at = EXCLUDED.updated_at,
                   updated_by = EXCLUDED.updated_by""",
            (scope, target, week_pct, day_pct, week_usd, day_usd,
             on_reached, _now(), updated_by),
        )
        conn.commit()
    return get_pool_cap(scope, target) or {}


def delete_pool_cap(scope: str, target: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM subscription_pool_caps WHERE scope = %s AND target = %s",
            (scope, target),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


# ---------------------------------------------------------------------------
# Provider windows — the vendor's 5-hour / weekly window state per OAuth
# subscription (schema: subscription_window_samples, subscription_window_alerts).
# Written by services/engines/subscription_windows.py, read by the pool's
# routing, the caps and the owner alerts.
# ---------------------------------------------------------------------------

# A headless turn reports the same windows on every response; identical
# values this close together are one observation.
_SAMPLE_COALESCE_S = 60

_SAMPLE_COLS = (
    "id, subscription_id, observed_at, source, five_hour_pct, five_hour_resets_at, "
    "seven_day_pct, seven_day_resets_at, data, hint"
)


def _json_col(value) -> dict:
    """JSONB arrives as a dict from psycopg's default loader and as text on a
    connection without the adapter; accept both."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _sample_row(row) -> dict:
    d = dict(row)
    d["data"] = _json_col(d.get("data"))
    return d


def _pct_or_none(value) -> float | None:
    return None if value is None else round(float(value), 3)


def _seconds_between(earlier: str, later: str) -> float:
    try:
        a = datetime.fromisoformat(earlier)
        b = datetime.fromisoformat(later)
    except ValueError:
        return float("inf")
    return (b - a).total_seconds()


def insert_window_sample(
    sub_id: str,
    *,
    observed_at: str,
    source: str,
    five_hour_pct: float | None,
    five_hour_resets_at: str | None,
    seven_day_pct: float | None,
    seven_day_resets_at: str | None,
    data: dict | None = None,
    hint: bool = False,
) -> bool:
    """Append one observation. Returns False when it coalesced into the latest
    row of the same source (same values, observed less than
    ``_SAMPLE_COALESCE_S`` after it): a poll is never swallowed by a stream
    event that read the same. ``hint``: a session's own report, which the
    readers below leave out unless they ask for it."""
    payload = data or {}
    with get_conn() as conn:
        last = conn.execute(
            f"""SELECT {_SAMPLE_COLS} FROM subscription_window_samples
                WHERE subscription_id = %s AND source = %s
                ORDER BY observed_at DESC LIMIT 1""",
            (sub_id, source),
        ).fetchone()
        if last is not None:
            same = (
                _pct_or_none(last["five_hour_pct"]) == _pct_or_none(five_hour_pct)
                and (last["five_hour_resets_at"] or None) == (five_hour_resets_at or None)
                and _pct_or_none(last["seven_day_pct"]) == _pct_or_none(seven_day_pct)
                and (last["seven_day_resets_at"] or None) == (seven_day_resets_at or None)
                and _json_col(last["data"]) == payload
            )
            if same and 0 <= _seconds_between(last["observed_at"], observed_at) < _SAMPLE_COALESCE_S:
                return False
        conn.execute(
            """INSERT INTO subscription_window_samples
               (subscription_id, observed_at, source, five_hour_pct, five_hour_resets_at,
                seven_day_pct, seven_day_resets_at, data, hint)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (sub_id, observed_at, source, five_hour_pct, five_hour_resets_at or None,
             seven_day_pct, seven_day_resets_at or None, json.dumps(payload), bool(hint)),
        )
        conn.commit()
        return True


def latest_window_samples(sub_ids: list[str], *, source: str | None = None,
                          hints: bool = False) -> dict[str, dict]:
    """The newest sample per subscription, keyed by subscription id;
    ``source`` restricts it to one kind (the newest poll, which alone
    carries the per-model windows). A session's own reports (``hint``) are
    left out; ``hints`` asks for those alone, for what the cards show."""
    ids = [s for s in sub_ids if s]
    if not ids:
        return {}
    where = "subscription_id = ANY(%s) AND hint = %s"
    params: list = [ids, bool(hints)]
    if source:
        where += " AND source = %s"
        params.append(source)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT DISTINCT ON (subscription_id) {_SAMPLE_COLS}
                FROM subscription_window_samples
                WHERE {where}
                ORDER BY subscription_id, observed_at DESC""",
            params,
        ).fetchall()
        return {r["subscription_id"]: _sample_row(r) for r in rows}


def window_samples_since(sub_id: str, since: str) -> list[dict]:
    """Samples from ``since`` on, oldest first, preceded by the last sample
    before it (the baseline a consumption delta starts from). A session's
    own reports (``hint``) are left out."""
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT * FROM (
                    (SELECT {_SAMPLE_COLS} FROM subscription_window_samples
                     WHERE subscription_id = %s AND observed_at < %s AND NOT hint
                     ORDER BY observed_at DESC LIMIT 1)
                    UNION ALL
                    (SELECT {_SAMPLE_COLS} FROM subscription_window_samples
                     WHERE subscription_id = %s AND observed_at >= %s AND NOT hint)
                ) t ORDER BY observed_at ASC, id ASC""",
            (sub_id, since, sub_id, since),
        ).fetchall()
        return [_sample_row(r) for r in rows]


def prune_window_samples(before: str) -> int:
    """Delete samples observed before an ISO instant. Returns the count."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM subscription_window_samples WHERE observed_at < %s",
            (before,),
        )
        conn.commit()
        return cur.rowcount or 0


def get_window_alert(sub_id: str, window_key: str, threshold: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT subscription_id, window_key, threshold, resets_at, fired_at
               FROM subscription_window_alerts
               WHERE subscription_id = %s AND window_key = %s AND threshold = %s""",
            (sub_id, window_key, threshold),
        ).fetchone()
        return dict(row) if row else None


def upsert_window_alert(
    sub_id: str, window_key: str, threshold: int, *, resets_at: str, fired_at: str,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO subscription_window_alerts
               (subscription_id, window_key, threshold, resets_at, fired_at)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (subscription_id, window_key, threshold) DO UPDATE SET
                   resets_at = EXCLUDED.resets_at,
                   fired_at = EXCLUDED.fired_at""",
            (sub_id, window_key, threshold, resets_at, fired_at),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Models CRUD
# ---------------------------------------------------------------------------

def list_models(layer: str | None = None) -> list[dict]:
    """List models, optionally filtered by layer."""
    with get_conn() as conn:
        if layer:
            rows = conn.execute(
                "SELECT * FROM execution_layer_models WHERE layer = %s ORDER BY is_builtin DESC, display_name",
                (layer,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM execution_layer_models ORDER BY layer, is_builtin DESC, display_name"
            ).fetchall()
        return [dict(r) for r in rows]


def add_model(
    layer: str,
    model_id: str,
    display_name: str,
    provider: str = "",
    is_builtin: bool = False,
    context_window: int = 0,
    pricing_input: float = 0,
    pricing_output: float = 0,
    pricing_cache_write: float = 0,
    pricing_cache_read: float = 0,
    supports_reasoning: bool = False,
    supports_xhigh: bool = False,
    tier: int | None = None,
    good_at: str = "",
) -> dict:
    """Add a model with optional pricing info. Returns the created record.
    An existing (layer, model_id) row is left untouched (ON CONFLICT DO
    NOTHING), so a re-add never changes a tier."""
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO execution_layer_models
               (layer, provider, model_id, display_name, is_builtin, enabled,
                context_window, pricing_input, pricing_output,
                pricing_cache_write, pricing_cache_read, supports_reasoning,
                supports_xhigh, tier, good_at, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT DO NOTHING""",
            (layer, provider, model_id, display_name, is_builtin,
             context_window, pricing_input, pricing_output,
             pricing_cache_write, pricing_cache_read,
             supports_reasoning, supports_xhigh, tier, good_at or "", now, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM execution_layer_models WHERE layer = %s AND model_id = %s",
            (layer, model_id),
        ).fetchone()
        return dict(row) if row else {}


def update_model(
    model_db_id: int,
    *,
    enabled: bool | None = None,
    context_window: int | None = None,
    pricing_input: float | None = None,
    pricing_output: float | None = None,
    pricing_cache_write: float | None = None,
    pricing_cache_read: float | None = None,
    supports_reasoning: bool | None = None,
    supports_xhigh: bool | None = None,
    tier: int | None = None,
    clear_tier: bool = False,
    good_at: str | None = None,
) -> dict | None:
    """Update a model (enable/disable, pricing, context window, reasoning,
    xhigh, tier). A tier describes the model, not one (layer, model) row:
    ``tier`` / ``clear_tier`` / ``good_at`` are applied to every row sharing
    the model_id so the id never carries two tiers."""
    sets: list[str] = []
    vals: list[Any] = []
    tier_sets: list[str] = []
    tier_vals: list = []
    if clear_tier:
        tier_sets.append("tier = NULL")
    elif tier is not None:
        tier_sets.append("tier = %s")
        tier_vals.append(tier)
    if good_at is not None:
        tier_sets.append("good_at = %s")
        tier_vals.append(good_at)
    if enabled is not None:
        sets.append("enabled = %s")
        vals.append(enabled)
    if context_window is not None:
        sets.append("context_window = %s")
        vals.append(context_window)
    if pricing_input is not None:
        sets.append("pricing_input = %s")
        vals.append(pricing_input)
    if pricing_output is not None:
        sets.append("pricing_output = %s")
        vals.append(pricing_output)
    if pricing_cache_write is not None:
        sets.append("pricing_cache_write = %s")
        vals.append(pricing_cache_write)
    if pricing_cache_read is not None:
        sets.append("pricing_cache_read = %s")
        vals.append(pricing_cache_read)
    if supports_reasoning is not None:
        sets.append("supports_reasoning = %s")
        vals.append(supports_reasoning)
    if supports_xhigh is not None:
        sets.append("supports_xhigh = %s")
        vals.append(supports_xhigh)
    if not sets and not tier_sets:
        return None
    now = _now()
    with get_conn() as conn:
        if sets:
            conn.execute(
                f"UPDATE execution_layer_models SET {', '.join(sets)}, updated_at = %s WHERE id = %s",
                [*vals, now, model_db_id],
            )
        if tier_sets:
            conn.execute(
                f"""UPDATE execution_layer_models SET {', '.join(tier_sets)}, updated_at = %s
                    WHERE model_id = (SELECT model_id FROM execution_layer_models WHERE id = %s)""",
                [*tier_vals, now, model_db_id],
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM execution_layer_models WHERE id = %s",
            (model_db_id,),
        ).fetchone()
        return dict(row) if row else None


def get_model(model_db_id: int) -> dict | None:
    """One execution_layer_models row by its db id."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM execution_layer_models WHERE id = %s", (model_db_id,),
        ).fetchone()
        return dict(row) if row else None


def delete_model(model_db_id: int) -> bool:
    """Delete a custom model. Returns True if deleted. Refuses to delete builtins."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM execution_layer_models WHERE id = %s AND is_builtin = FALSE",
            (model_db_id,),
        )
        conn.commit()
        return cur.rowcount > 0


def sync_builtin_models(layer: str, models: list[dict],
                        successors: dict[str, str] | None = None) -> int:
    """Sync predefined models from LayerCapabilities into DB.

    Adds missing builtins, updates existing builtins to fully match the registry
    (provider, context_window, pricing, reasoning, xhigh — so release price/model
    updates propagate to existing installs), promotes user-added custom entries to
    builtin when the registry adopts them, and removes stale builtins no longer in
    the config. Preserves admin enable/disable state for current builtins; admin
    pricing customization applies to custom (non-builtin) models only.

    Writes only what drifted: the update of an existing built-in matches a row
    whose registry fields differ (compared in SQL, the prices as ``real``, the
    column's type), and the transaction commits only when a statement changed
    a row. Returns the number of rows written, 0 when nothing drifted.

    Custom→builtin promotion: if a user previously added a model as custom
    (is_builtin=FALSE) and that same model_id now appears in the registry,
    the existing row is flipped to is_builtin=TRUE with the registry's
    display_name/pricing/etc. This is the expected self-hosted upgrade path —
    users who added a model ahead of us don't end up with a duplicate or a
    stale custom entry after the platform ships the model as built-in.

    ``successors`` (``config.MODEL_SUCCESSORS``): a built-in this sync inserts
    takes the admin's switch of the built-ins on this engine whose chain ends
    at it, whenever it ships (before or with their retirement): on when any of
    them is on. A successor already there keeps its own switch.
    """
    now = _now()
    with get_conn() as conn:
        current_ids = set()
        changed = 0
        switches = {str(r["model_id"]): bool(r["enabled"]) for r in conn.execute(
            "SELECT model_id, enabled FROM execution_layer_models WHERE layer = %s AND is_builtin = TRUE",
            (layer,)).fetchall()}
        for m in models:
            model_id = m.get("value", "")
            if not model_id:
                continue  # skip "System Default" entry
            current_ids.add(model_id)
            display_name = m.get("label", model_id)
            provider = m.get("provider", "")
            ctx_win = m.get("context_window", 0)
            p_in = m.get("pricing_input", 0)
            p_out = m.get("pricing_output", 0)
            p_cw = m.get("pricing_cache_write", 0)
            p_cr = m.get("pricing_cache_read", 0)
            reasoning = m.get("supports_reasoning", False)
            xhigh = m.get("supports_xhigh", False)
            tier = m.get("tier")
            good_at = m.get("good_at") or ""
            # Promote any existing custom row with the same (layer, model_id)
            # to builtin and apply the registry's metadata (the admin's tier
            # on that row is replaced by the registry's). Runs BEFORE the
            # insert so the UNIQUE(layer, model_id) constraint doesn't block it.
            cur = conn.execute(
                """UPDATE execution_layer_models
                   SET is_builtin = TRUE,
                       display_name = %s,
                       provider = %s,
                       context_window = %s,
                       pricing_input = %s,
                       pricing_output = %s,
                       pricing_cache_write = %s,
                       pricing_cache_read = %s,
                       supports_reasoning = %s,
                       supports_xhigh = %s,
                       tier = %s,
                       good_at = %s,
                       updated_at = %s
                   WHERE layer = %s AND model_id = %s AND is_builtin = FALSE""",
                (display_name, provider, ctx_win, p_in, p_out, p_cw, p_cr,
                 reasoning, xhigh, tier, good_at, now, layer, model_id),
            )
            changed += cur.rowcount or 0
            # Insert new builtins (with pricing + reasoning + xhigh + tier)
            cur = conn.execute(
                """INSERT INTO execution_layer_models
                   (layer, provider, model_id, display_name, is_builtin, enabled,
                    context_window, pricing_input, pricing_output,
                    pricing_cache_write, pricing_cache_read, supports_reasoning,
                    supports_xhigh, tier, good_at, created_at, updated_at)
                   VALUES (%s, %s, %s, %s, TRUE, TRUE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (layer, provider, model_id, display_name,
                 ctx_win, p_in, p_out, p_cw, p_cr, reasoning, xhigh, tier, good_at, now, now),
            )
            inserted = bool(cur.rowcount)
            changed += cur.rowcount or 0
            replaced = [on for old, on in switches.items()
                        if old != model_id and successors and _chain_end(successors, old) == model_id]
            if inserted and replaced and not any(replaced):
                conn.execute(
                    "UPDATE execution_layer_models SET enabled = FALSE WHERE layer = %s AND model_id = %s",
                    (layer, model_id),
                )
            # Update existing builtins to fully match the registry — provider,
            # context_window, pricing, reasoning, xhigh and tier all follow the
            # registry. The platform owns builtin model definitions, so price /
            # context updates shipped in a release propagate to existing installs
            # on the next sync (no DB shadow). `enabled` is NOT touched here, so
            # admin enable/disable choices are preserved. Admins customize pricing
            # via custom (non-builtin) models, not by editing builtin rows. A row
            # already equal to the registry is left alone (its updated_at too).
            cur = conn.execute(
                """UPDATE execution_layer_models
                   SET provider = %s,
                       context_window = %s,
                       pricing_input = %s,
                       pricing_output = %s,
                       pricing_cache_write = %s,
                       pricing_cache_read = %s,
                       supports_reasoning = %s,
                       supports_xhigh = %s,
                       tier = %s,
                       good_at = %s,
                       updated_at = %s
                   WHERE layer = %s AND model_id = %s AND is_builtin = TRUE
                     AND (provider IS DISTINCT FROM %s
                          OR context_window IS DISTINCT FROM %s
                          OR pricing_input IS DISTINCT FROM %s::real
                          OR pricing_output IS DISTINCT FROM %s::real
                          OR pricing_cache_write IS DISTINCT FROM %s::real
                          OR pricing_cache_read IS DISTINCT FROM %s::real
                          OR supports_reasoning IS DISTINCT FROM %s
                          OR supports_xhigh IS DISTINCT FROM %s
                          OR tier IS DISTINCT FROM %s
                          OR good_at IS DISTINCT FROM %s)""",
                (provider, ctx_win, p_in, p_out, p_cw, p_cr, reasoning, xhigh,
                 tier, good_at, now, layer, model_id,
                 provider, ctx_win, p_in, p_out, p_cw, p_cr, reasoning, xhigh,
                 tier, good_at),
            )
            changed += cur.rowcount or 0
        # Remove stale builtins no longer in config
        if current_ids:
            # Use ANY(%s) with a list for IN-clause (psycopg3 way)
            cur = conn.execute(
                """DELETE FROM execution_layer_models
                    WHERE layer = %s AND is_builtin = TRUE
                    AND model_id != ALL(%s)""",
                (layer, list(current_ids)),
            )
            changed += cur.rowcount or 0
        if changed:
            conn.commit()
        else:
            conn.rollback()
    return changed


def custom_model_layers(model_id: str) -> set[str]:
    """The engines where an admin has (re-)added ``model_id`` as a custom row
    (``is_builtin = FALSE``): there the retired model was chosen to stay."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT layer FROM execution_layer_models WHERE model_id = %s AND is_builtin = FALSE",
            (model_id,),
        ).fetchall()
    return {str(r["layer"]) for r in rows}


def custom_model_exists(model_id: str, layers: Iterable[str] = ()) -> bool:
    """Whether ``model_id`` is a custom row on one of ``layers``, or on any
    engine when ``layers`` is empty (a pin whose engine is decided later)."""
    found = custom_model_layers(model_id)
    wanted = {layer for layer in layers if layer}
    return bool(found & wanted) if wanted else bool(found)


def _chain_end(successors: dict[str, str], model_id: str) -> str:
    """``model_id`` followed through ``successors`` to the end of its chain
    (cycle-safe) — the same rule as ``config.successor_model``, kept local so
    storage never imports the registry."""
    cur, seen = model_id, set()
    while cur in successors and cur not in seen:
        seen.add(cur)
        cur = successors[cur]
    return cur


def remap_retired_models(successors: dict[str, str]) -> dict[str, int]:
    """The boot walk over ``config.MODEL_SUCCESSORS`` (startup.py): every
    retired id is remapped to the END of its chain (``claude-opus-4-8[1m]``
    lands on ``claude-opus-5-5`` however the dict is ordered), except where an
    admin re-added it as a custom row (``remap_retired_model``'s ``kept_on``):
    the walk runs on every boot and would otherwise rewrite those pins at each
    restart. Returns ``{old_id: rows remapped}``; one failing entry never stops
    the others."""
    remapped: dict[str, int] = {}
    for old_id in successors:
        new_id = _chain_end(successors, old_id)
        try:
            kept_on = custom_model_layers(old_id)
            if kept_on:
                logger.info("retired-model remap %s -> %s keeps the pins its custom rows serve (%s)",
                            old_id, new_id, ", ".join(sorted(kept_on)))
            remapped[old_id] = remap_retired_model(old_id, new_id, kept_on=kept_on)
        except Exception:
            logger.exception("retired-model remap %s -> %s failed (non-fatal)", old_id, new_id)
    return remapped


def _pins_kept(conn, old_id: str, kept_on: set[str]) -> tuple[list[str], list[str]]:
    """The agents and the chats whose pin of ``old_id`` an engine in
    ``kept_on`` serves: an agent's pin is read on every engine it allows, a
    chat's on its own engine (the agent's when the chat names none)."""
    from storage.agents.agent_store import _get_execution_paths
    agents = [
        str(row["slug"]) for row in conn.execute(
            "SELECT slug, execution_path, execution_paths FROM agents WHERE default_model = %s",
            (old_id,)).fetchall()
        if set(_get_execution_paths(dict(row))) & kept_on
    ]
    chats = [
        str(row["id"]) for row in conn.execute(
            """SELECT c.id FROM chats c LEFT JOIN agents a ON a.slug = c.agent
                WHERE c.model = %s
                  AND COALESCE(NULLIF(c.execution_path, ''), a.execution_path, '') = ANY(%s)""",
            (old_id, sorted(kept_on))).fetchall()
    ]
    return agents, chats


def remap_retired_model(old_id: str, new_id: str, *, kept_on: set[str] | None = None) -> int:
    """One-time remap of a retired builtin model id onto its successor.

    Rewrites every persisted pin of ``old_id`` to ``new_id``:
    ``agents.default_model`` (per-agent pin) and ``chats.model`` (per-chat
    override) and ``dynamic_tasks.override_model`` (the per-task pin — since
    2026-08-16 a schedule's model choice PERSISTS, so a retired id would sit
    on the row until the next fire and then 400 at validation) and
    ``agent_outside.wrapup_model`` (the wrap-up's pin, which its settings
    card shows as stored). Delegate spawns need no entry of their own: they
    write the same column. Plain UPDATEs are idempotent: after the first
    boot all four match zero rows.
    ``updated_at`` is deliberately NOT bumped (an administrative rewrite must
    not reorder chat lists).
    ``kept_on``: the engines where an admin kept ``old_id`` as a custom row.
    An agent's pin stays when any engine the agent allows is one of them, a
    chat's when its own engine is, and a task's and a wrap-up's pin, whose
    engine is decided at the run, stay when there is any.
    Returns the total number of rows remapped.
    """
    kept_on = kept_on or set()
    with get_conn() as conn:
        remapped: dict[str, int] = {}
        kept_agents, kept_chats = _pins_kept(conn, old_id, kept_on) if kept_on else ([], [])
        for table, col, key, kept in (("agents", "default_model", "slug", kept_agents),
                                      ("chats", "model", "id", kept_chats),
                                      ("dynamic_tasks", "override_model", "", []),
                                      ("agent_outside", "wrapup_model", "", [])):
            if kept_on and not key:
                continue
            cur = conn.execute(
                f"UPDATE {table} SET {col} = %s WHERE {col} = %s"
                + (f" AND {key} <> ALL(%s)" if key else ""),
                (new_id, old_id, *([kept] if key else [])),
            )
            if cur.rowcount:
                remapped[f"{table}.{col}"] = cur.rowcount
        conn.commit()
    if remapped.get("agents.default_model"):
        # The agents API answers from agent_store's in-process cache, which a
        # boot fills before this walk runs: left alone it serves the retired
        # id until the next agent write, and the dashboard seeds new chats
        # from the first offered model instead of the successor.
        from storage.agents import agent_store
        agent_store._invalidate_cache()
    total = sum(remapped.values())
    if total:
        detail = ", ".join(f"{k}={v}" for k, v in remapped.items())
        logger.info("Startup: remapped retired model %s -> %s (%s)", old_id, new_id, detail)
    return total


def seed_hosted_llm_subscriptions(relay_rows: list[tuple[str, str]]) -> None:
    """Default-on hosted LLM: ensure a relay platform subscription exists for each
    ``(layer, provider)`` in ``relay_rows`` — the relay-backed providers of
    every engine that takes ``relay`` rows, resolved by the caller from the
    descriptors (storage reads no registry) — ONCE.

    A ``hosted_llm_seeded`` platform-settings flag guards re-seeding, so an admin
    who later disables a provider isn't silently re-enabled on the next restart.
    New installs (and the first upgrade to this version) get hosted LLM on by
    default; it only actually serves traffic on a paid, in-credit install (else the
    dashboard shows the layer as "not configured"). Idempotent + safe on
    community/air-gapped installs (the relay simply refuses at mint time)."""
    from storage import database as db
    if db.get_platform_setting("hosted_llm_seeded"):
        return
    for layer in sorted({layer for layer, _ in relay_rows}):
        existing = {
            s.get("provider") for s in list_subscriptions(
                layer=layer, contribute_platform=True, include_disabled=True,
            )
            if s.get("auth_type") == "relay"
        }
        for row_layer, provider in relay_rows:
            if row_layer == layer and provider not in existing:
                add_subscription(
                    layer=layer, provider=provider, auth_type="relay",
                    owner_sub="", use_personal=False, contribute_platform=True,
                    label="OtoDock Hosted", credential_data={},
                )
    db.set_platform_setting("hosted_llm_seeded", "1")


# ---------------------------------------------------------------------------
# User platform auth
# ---------------------------------------------------------------------------

def get_user_allow_platform_auth(user_sub: str) -> bool:
    """Whether a person may borrow the shared keys (their Platform Auth
    switch). A name no person holds borrows nothing."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT allow_platform_auth FROM users WHERE sub = %s",
            (user_sub,),
        ).fetchone()
        return bool(row["allow_platform_auth"]) if row else False


def set_user_allow_platform_auth(user_sub: str, allowed: bool) -> None:
    """Toggle platform auth for a user."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET allow_platform_auth = %s WHERE sub = %s",
            (allowed, user_sub),
        )
        conn.commit()


def clear_contribute_platform_for_owner(owner_sub: str) -> int:
    """Pull all of an owner's subscriptions out of the shared platform pool.

    Called on admin demotion (a non-admin may not contribute). Returns the number
    of rows changed. The resolver's owner-is-admin JOIN already excludes a
    non-admin's rows in real time; this keeps the stored state consistent.
    """
    if not owner_sub:
        return 0
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE execution_layer_subscriptions
               SET contribute_platform = FALSE, updated_at = %s
               WHERE owner_sub = %s AND contribute_platform = TRUE""",
            (_now(), owner_sub),
        )
        conn.commit()
        return cur.rowcount


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _row_to_dict(row: dict) -> dict:
    """Convert a subscription row to a dict, masking credential data."""
    d = dict(row)
    # Never expose raw encrypted credential data in list responses
    has_creds = bool(d.pop("credential_data_enc", None))
    # Add masked indicator
    d["has_credentials"] = has_creds
    return d


def get_subscription_unlocked(conn, sub_id: str) -> dict:
    """Get subscription within an already-open connection."""
    row = conn.execute(
        "SELECT * FROM execution_layer_subscriptions WHERE id = %s",
        (sub_id,),
    ).fetchone()
    return _row_to_dict(row) if row else {}
