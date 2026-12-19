"""The community texts the platform keeps for a community agent
(``agent_community_personas``).

Each row is a text of the catalog's template. The agent's newest one is its
community's part, read first in its prompt and written by nothing a session
reaches; an older one is a text an update replaced, kept with its version.

The text lives here, beside the agent's row and never in it: the agents cache
and the routes that return a whole row never carry it. ``put`` is the one
writer of the table: every rule of a row is checked there. The table is
created by ``storage.agents.schema.init_community_personas``.
"""

from __future__ import annotations

import hashlib

from storage.pg import get_conn

#: What put a row here, in a word: the install, or the move's installed text;
#: an update.
WHYS = ("install", "update")
#: The rows an agent keeps, newest first.
KEEP = 10


class PersonaRefused(ValueError):
    """A row the table never takes: an empty or blank text, a text whose hash
    is not the one its caller was shown, an unknown reason."""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def put(conn, agent: str, *, version: str, text: str, why: str, by_sub: str = "",
        expected_sha: str | None = None) -> int:
    """Add one row on the caller's connection (its transaction), then keep
    the agent's ``KEEP`` newest rows: its community's part and the texts
    updates replaced.
    Refuses (``PersonaRefused``) a text that is empty or blank, a text whose
    SHA-256 is not ``expected_sha`` when one is given, and an unknown reason.
    Returns the row's id."""
    if why not in WHYS:
        raise PersonaRefused(f"unknown reason {why!r}")
    if not text.strip():
        raise PersonaRefused("an empty community text is no community's part")
    digest = sha256(text)
    if expected_sha is not None and digest != expected_sha:
        raise PersonaRefused("the text is not the one that was shown")
    row = conn.execute(
        "INSERT INTO agent_community_personas (agent, version, text, sha256, why, by_sub) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (agent, version or "", text, digest, why, by_sub or ""),
    ).fetchone()
    conn.execute(
        """DELETE FROM agent_community_personas
           WHERE agent = %(a)s
             AND id NOT IN (SELECT id FROM agent_community_personas
                            WHERE agent = %(a)s ORDER BY id DESC LIMIT %(keep)s)""",
        {"a": agent, "keep": KEEP},
    )
    return int(row["id"])


def current(agent: str) -> dict | None:
    """The agent's community's part: ``{id, version, text, sha256, at}`` of
    its newest row, None when it has none."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, version, text, sha256, at FROM agent_community_personas "
            "WHERE agent = %s ORDER BY id DESC LIMIT 1",
            (agent,),
        ).fetchone()
    return dict(row) if row else None


def has_community_part(agent: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM agent_community_personas WHERE agent = %s LIMIT 1",
            (agent,),
        ).fetchone()
    return row is not None


def kept(agent: str) -> list[dict]:
    """The texts updates replaced, newest first, without their text:
    ``{id, version, why, by_sub, at}``."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, version, why, by_sub, at FROM agent_community_personas
               WHERE agent = %s
                 AND id <> COALESCE((SELECT max(id) FROM agent_community_personas WHERE agent = %s), -1)
               ORDER BY id DESC""",
            (agent, agent),
        ).fetchall()
    return [dict(r) for r in rows]


def kept_text(agent: str, row_id: int) -> dict | None:
    """One row of the agent with its text, None when the agent has no such row."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, version, text, sha256, why, by_sub, at FROM agent_community_personas "
            "WHERE agent = %s AND id = %s",
            (agent, row_id),
        ).fetchone()
    return dict(row) if row else None


def next_text(agent: str, after_id: int) -> str | None:
    """The text of the agent's next row after ``after_id``, None when there
    is none."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT text FROM agent_community_personas WHERE agent = %s AND id > %s "
            "ORDER BY id ASC LIMIT 1",
            (agent, after_id),
        ).fetchone()
    return str(row["text"]) if row else None


def community_texts(agent: str) -> list[str]:
    """The agent's community texts, newest first: its community's part,
    then the earlier ones it still keeps."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT text FROM agent_community_personas WHERE agent = %s ORDER BY id DESC",
            (agent,),
        ).fetchall()
    return [str(r["text"]) for r in rows]
