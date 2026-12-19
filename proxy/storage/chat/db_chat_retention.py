"""What the retention sweeps read and mark: the chats whose session may age out, the
session references a machine or a phone line still holds, and the chats flagged
for retention.

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

from storage.pg import get_conn


def get_retention_candidate_chats(cutoff_iso: str, *,
                                  fileless_paths: list[str]) -> list[dict]:
    """Chats whose LOCAL on-disk session may be aged out by the retention
    sweep (services/infra/retention.py). Remote-pinned chats are the satellite's
    business; ''-target rows (post-#11 machine deletion) already have NULL
    session ids. ``fileless_paths`` is the resolved list of engines that keep
    NO session files (the caller reads it off the registry:
    ``behaviour.rebuilds_history_from_db`` — a SQL literal cannot read a
    descriptor); their chats are skipped, every other ``execution_path`` —
    the empty default included — is a candidate, and an empty list skips
    nothing.
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, user_sub, agent, session_id, codex_thread_id
                 FROM chats
                WHERE execution_target = 'local'
                  AND execution_path <> ALL(%s)
                  AND (session_id IS NOT NULL OR codex_thread_id IS NOT NULL)
                  AND updated_at < %s""",
            (list(fileless_paths), cutoff_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def get_remote_retention_candidate_chats(cutoff_iso: str, *,
                                         fileless_paths: list[str]) -> list[dict]:
    """The remote half of ``get_retention_candidate_chats``: chats pinned to
    a machine (``execution_target`` neither ``'local'`` nor ``''``) whose
    session there may be aged out, with the machine they are pinned to.
    The same engine and age rules."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, user_sub, agent, session_id, codex_thread_id, execution_target
                 FROM chats
                WHERE execution_target NOT IN ('local', '')
                  AND execution_path <> ALL(%s)
                  AND (session_id IS NOT NULL OR codex_thread_id IS NOT NULL)
                  AND updated_at < %s""",
            (list(fileless_paths), cutoff_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def get_session_refs_by_target() -> dict[str, set[str]]:
    """Every session and thread id a row still points at, keyed by the
    row's stored ``execution_target`` as it is (the caller asks
    ``core.placement`` which machine, if any, a value names), or by the
    compute machine on another host its engine record lives on
    (``compute_machine``: its pin stays ``local``);
    ``dynamic_tasks``' refs are under ``""``. The remote retention pass
    reads it after the flagging, so an aged chat's old ids are in no
    list."""
    by_target: dict[str, set[str]] = {"": set()}
    with get_conn() as conn:
        for r in conn.execute(
            "SELECT execution_target, compute_machine, session_id, codex_thread_id FROM chats "
            "WHERE session_id IS NOT NULL OR codex_thread_id IS NOT NULL"
        ).fetchall():
            bucket = by_target.setdefault(r["compute_machine"] or r["execution_target"] or "", set())
            for ref in (r["session_id"], r["codex_thread_id"]):
                if ref:
                    bucket.add(ref)
        for sql in (
            "SELECT DISTINCT continue_session AS r FROM dynamic_tasks "
            "WHERE continue_session IS NOT NULL AND continue_session != ''",
            "SELECT DISTINCT on_complete_session_id AS r FROM dynamic_tasks "
            "WHERE on_complete_session_id IS NOT NULL AND on_complete_session_id != ''",
        ):
            by_target[""].update(r["r"] for r in conn.execute(sql).fetchall())
    return by_target


def get_phone_chats(cutoff_iso: str | None = None) -> list[dict]:
    """The agent's phone conversations (``source_type='phone'`` with the
    ``phone`` owner) — all of them, or only those untouched since
    ``cutoff_iso``. The caller-data retention sweep and "Forget all" delete
    them whole (rows, messages, session files) —
    services/infra/external_retention.py. A call on a route tied to a person
    is that person's own chat and is not caller data."""
    sql = ("SELECT id, agent, session_id, codex_thread_id, updated_at FROM chats "
           "WHERE source_type = 'phone' AND user_sub = 'phone'")
    params: list = []
    if cutoff_iso:
        sql += " AND updated_at < %s"
        params.append(cutoff_iso)
    with get_conn() as conn:
        rows = conn.execute(sql + " ORDER BY updated_at", params).fetchall()
        return [dict(r) for r in rows]


def get_protected_session_refs(cutoff_iso: str) -> tuple[set[str], set[str]]:
    """Session/thread ids referenced by ANY chat fresher than the cutoff.

    Sessions are shared across chat rows (continue_session delegation runs
    reuse one session id on a fresh task chat each round) — an aged sibling
    row must never get the shared file deleted out from under the live chain.
    """
    with get_conn() as conn:
        sids = {
            r["session_id"] for r in conn.execute(
                "SELECT DISTINCT session_id FROM chats "
                "WHERE updated_at >= %s AND session_id IS NOT NULL",
                (cutoff_iso,),
            ).fetchall()
        }
        tids = {
            r["codex_thread_id"] for r in conn.execute(
                "SELECT DISTINCT codex_thread_id FROM chats "
                "WHERE updated_at >= %s AND codex_thread_id IS NOT NULL",
                (cutoff_iso,),
            ).fetchall()
        }
        return sids, tids


def get_all_session_refs() -> set[str]:
    """Every session/thread id any DB row still points at — the orphan-pass
    reference set. Includes dynamic_tasks' session refs (continue_session
    delegation + on-complete notify), which outlive their chat rows.
    """
    refs: set[str] = set()
    with get_conn() as conn:
        for sql in (
            "SELECT DISTINCT session_id AS r FROM chats WHERE session_id IS NOT NULL",
            "SELECT DISTINCT codex_thread_id AS r FROM chats WHERE codex_thread_id IS NOT NULL",
            "SELECT DISTINCT continue_session AS r FROM dynamic_tasks "
            "WHERE continue_session IS NOT NULL AND continue_session != ''",
            "SELECT DISTINCT on_complete_session_id AS r FROM dynamic_tasks "
            "WHERE on_complete_session_id IS NOT NULL AND on_complete_session_id != ''",
        ):
            refs.update(r["r"] for r in conn.execute(sql).fetchall())
    return refs


# Chats per retention UPDATE: the first sweep of a large install flags
# thousands at once, and one statement for all of them could outlast the
# pool's statement timeout.
_RETENTION_FLAG_BATCH = 500


def flag_chats_for_retention(chat_ids: list[str], cutoff_iso: str) -> list[str]:
    """Transition aged-out chats to the reseed flow, in committed batches;
    returns the ids actually flagged. ``cutoff_iso`` is the candidate
    query's cutoff: a chat resumed since that query (its ``updated_at``
    moved past the cutoff) is left alone, and the sweep keeps its files.

    Mirrors remote_store.delete_remote_machine's chat transition. Deliberately
    NOT update_chat: that helper bumps updated_at, which would float every
    aged chat to the top of the chat list the moment the sweep runs.
    """
    if not chat_ids:
        return []
    flagged: list[str] = []
    with get_conn() as conn:
        for i in range(0, len(chat_ids), _RETENTION_FLAG_BATCH):
            rows = conn.execute(
                """UPDATE chats
                      SET session_id = NULL, codex_thread_id = NULL,
                          pending_history_seed = 'retention',
                          last_turn_aborted = FALSE, last_abort_graceful = FALSE,
                          context_used = 0
                    WHERE id = ANY(%s) AND updated_at < %s
                RETURNING id""",
                (chat_ids[i:i + _RETENTION_FLAG_BATCH], cutoff_iso),
            ).fetchall()
            conn.commit()
            flagged.extend(r["id"] for r in rows)
    return flagged
