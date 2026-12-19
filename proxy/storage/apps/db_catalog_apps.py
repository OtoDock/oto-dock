"""The record of each app an agent holds from the community catalog: one row
per (agent, slug) in ``catalog_apps``, whether a template carried the app, a
template named it or a manager added it alone (``services/community/catalog_apps.py``).
The row keeps the kind, the version and the item the copies are compared
with, and the consent that approves a copy with no card. The app's copies
are ``pinned_apps`` rows; its stored copy is a folder under the agent's
``config/community/``.

Synchronous psycopg calls, run through ``run_db`` / ``asyncio.to_thread``
like the other app stores.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from storage.pg import get_conn

#: The kinds of an app: one copy for the team, or one for each member.
KIND_AGENT = "agent"
KIND_USER = "user"
KINDS = (KIND_AGENT, KIND_USER)

_COLUMNS = ("agent, slug, template, entry, kind, version, item, consent, lineage_done, "
            "installed_by, installed_at, updated_at, notified_version, notified_at")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(r: Any) -> dict[str, Any]:
    out = dict(r)
    for key in ("item", "consent"):
        value = out.get(key)
        if isinstance(value, str):
            value = json.loads(value or "{}")
        out[key] = value if isinstance(value, dict) else {}
    return out


def get(agent: str, slug: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        r = conn.execute(f"SELECT {_COLUMNS} FROM catalog_apps WHERE agent=%s AND slug=%s",
                         (agent, slug)).fetchone()
    return _row(r) if r else None


def list_for_agent(agent: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM catalog_apps WHERE agent=%s ORDER BY slug",
                            (agent,)).fetchall()
    return [_row(r) for r in rows]


def list_for_template(agent: str, template: str) -> list[dict[str, Any]]:
    """The apps a template brought to this agent, carried or named."""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM catalog_apps WHERE agent=%s AND template=%s ORDER BY slug",
            (agent, template)).fetchall()
    return [_row(r) for r in rows]


def list_by_entry(entry: str, agent: str = "") -> list[dict[str, Any]]:
    """Every agent's record of one catalog entry, or ``agent``'s alone, under
    whatever slug each holds it."""
    where, args = ("entry=%s AND agent=%s", (entry, agent)) if agent else ("entry=%s", (entry,))
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM catalog_apps WHERE {where} ORDER BY agent, slug", args).fetchall()
    return [_row(r) for r in rows]


def list_entries() -> list[dict[str, Any]]:
    """Every record that names a catalog entry, for the store's rows."""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM catalog_apps WHERE entry <> '' ORDER BY entry, agent").fetchall()
    return [_row(r) for r in rows]


def upsert(agent: str, slug: str, *, template: str, entry: str, kind: str, version: str,
           item: dict[str, Any], consent: dict[str, Any], installed_by: str) -> None:
    """Write one record. A record that exists keeps who installed it and
    when, and takes everything else."""
    if kind not in KINDS:
        raise ValueError(f"unknown app kind {kind!r}")
    now = _now()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO catalog_apps (agent, slug, template, entry, kind, version, item, consent,
                                         installed_by, installed_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
               ON CONFLICT (agent, slug) DO UPDATE
               SET template = EXCLUDED.template, entry = EXCLUDED.entry, kind = EXCLUDED.kind,
                   version = EXCLUDED.version, item = EXCLUDED.item, consent = EXCLUDED.consent,
                   updated_at = EXCLUDED.updated_at""",
            (agent, slug, template, entry, kind, version, json.dumps(item), json.dumps(consent),
             installed_by, now, now),
        )
        conn.commit()


def replace_template_rows(agent: str, template: str, rows: list[dict[str, Any]]) -> None:
    """A template update's new version of its apps, in one transaction: the
    template's rows the new version lacks go, each app it ships is written
    (``rows``: ``slug, entry, kind, version, item, consent``). A row of the
    same slug that another template or a lone install holds is never
    touched: the template's seed of that slug is refused before it is cut."""
    now = _now()
    slugs = [str(r["slug"]) for r in rows]
    with get_conn() as conn:
        conn.execute("DELETE FROM catalog_apps WHERE agent=%s AND template=%s AND NOT (slug = ANY(%s))",
                     (agent, template, slugs))
        for r in rows:
            if r["kind"] not in KINDS:
                raise ValueError(f"unknown app kind {r['kind']!r}")
            conn.execute(
                """INSERT INTO catalog_apps (agent, slug, template, entry, kind, version, item, consent,
                                             installed_by, installed_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
                   ON CONFLICT (agent, slug) DO UPDATE
                   SET entry = EXCLUDED.entry, kind = EXCLUDED.kind, version = EXCLUDED.version,
                       item = EXCLUDED.item, consent = EXCLUDED.consent, updated_at = EXCLUDED.updated_at
                   WHERE catalog_apps.template = EXCLUDED.template""",
                (agent, str(r["slug"]), template, str(r.get("entry") or ""), r["kind"],
                 str(r.get("version") or ""), json.dumps(r.get("item") or {}),
                 json.dumps(r.get("consent") or {}), str(r.get("installed_by") or ""), now, now),
            )
        conn.commit()


def mark_notified(agent: str, slug: str, version: str) -> None:
    """The daily notice told this version: ``notified_at`` keeps when it first
    saw it."""
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET notified_version = %s, notified_at = %s "
                     "WHERE agent=%s AND slug=%s AND notified_version <> %s",
                     (version, _now(), agent, slug, version))
        conn.commit()


def mark_lineage_done(agent: str, slug: str) -> None:
    """The record's copies hold their lineage, judged once against the item
    the record held then: no later run judges them again."""
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET lineage_done = TRUE WHERE agent=%s AND slug=%s", (agent, slug))
        conn.commit()


def delete(agent: str, slug: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM catalog_apps WHERE agent=%s AND slug=%s", (agent, slug))
        conn.commit()
        return bool(cur.rowcount)
