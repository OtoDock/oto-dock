"""What each open document was built from and the time its file answered the
editor, kept across a restart of the server (``api/media/wopi_bases.py``).

One row per raw WOPI id (a path and a document generation). Memory is the
working copy: a route reads a row only when memory has nothing for its id,
and writes memory's changes here before it answers. Each part of a
row (the base, the answer) carries the time memory took it, and a write
replaces a part only with a newer one, so writes that land out of order
leave the newest. ``agent`` is the pass's agent claim, so a document on a
computer (whose path starts with the host cache's folder) goes with its agent
too.

All functions are synchronous: call them through ``run_db``.
"""

from storage.pg import get_conn

# A row nobody wrote for this long goes at the daily sweep: a document open
# that long with no load and no save is judged after a restart as before.
KEEP_DAYS = 30

_PUT_BASE = (
    "INSERT INTO wopi_document_bases "
    "(file_id, agent, base_hash, base_size, base_mtime_ns, base_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, now()) "
    "ON CONFLICT (file_id) DO UPDATE SET agent = EXCLUDED.agent, base_hash = EXCLUDED.base_hash, "
    "base_size = EXCLUDED.base_size, base_mtime_ns = EXCLUDED.base_mtime_ns, base_at = EXCLUDED.base_at, "
    "updated_at = now() "
    "WHERE wopi_document_bases.base_at IS NULL OR wopi_document_bases.base_at < EXCLUDED.base_at"
)
_PUT_ANSWER = (
    "INSERT INTO wopi_document_bases "
    "(file_id, agent, answer, answer_size, answer_mtime_ns, answer_hash, answer_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, now()) "
    "ON CONFLICT (file_id) DO UPDATE SET agent = EXCLUDED.agent, answer = EXCLUDED.answer, "
    "answer_size = EXCLUDED.answer_size, answer_mtime_ns = EXCLUDED.answer_mtime_ns, "
    "answer_hash = EXCLUDED.answer_hash, answer_at = EXCLUDED.answer_at, updated_at = now() "
    "WHERE wopi_document_bases.answer_at IS NULL OR wopi_document_bases.answer_at < EXCLUDED.answer_at"
)


def get(file_id: str) -> dict | None:
    """The stored row of one WOPI id, None when there is none."""
    with get_conn() as conn:
        return conn.execute("SELECT * FROM wopi_document_bases WHERE file_id = %s", (file_id,)).fetchone()


def put(agent: str, items: list[dict]) -> None:
    """Write ``items``, each a base (``kind`` "base": ``base_hash``,
    ``base_size``, ``base_mtime_ns``) or an answer (``kind`` "answer":
    ``answer``, ``answer_size``, ``answer_mtime_ns``, ``answer_hash``) of its
    ``file_id``, with ``at``, the time memory took it."""
    with get_conn() as conn:
        for item in items:
            if item["kind"] == "base":
                conn.execute(_PUT_BASE, (item["file_id"], agent, item["base_hash"], item["base_size"],
                                         item["base_mtime_ns"], item["at"]))
            else:
                conn.execute(_PUT_ANSWER, (item["file_id"], agent, item["answer"], item["answer_size"],
                                           item["answer_mtime_ns"], item["answer_hash"], item["at"]))
        conn.commit()


def delete_older_than(days: int, *, dry_run: bool = False) -> int:
    """The retention pass: every row nobody wrote for ``days`` days; how many
    (counted only on a dry run)."""
    with get_conn() as conn:
        if dry_run:
            row = conn.execute(
                "SELECT count(*) AS n FROM wopi_document_bases WHERE updated_at < now() - make_interval(days => %s)",
                (days,),
            ).fetchone()
            return int(row["n"]) if row else 0
        cur = conn.execute(
            "DELETE FROM wopi_document_bases WHERE updated_at < now() - make_interval(days => %s)", (days,),
        )
        conn.commit()
        return cur.rowcount
