"""Agent deletion is a full, clean teardown.

Reinstalling a slug after deleting it must start from a blank slate — no stale
remote-machine attachment, no resurrectable chat URL, no recover-bin leftovers.
These tests pin every table/path ``agent_store.delete_agent`` (+ the endpoint's
recover-bin FS purge) is responsible for.

Run: cd proxy && venv/bin/pytest tests/agents/test_agent_delete_cleanup.py -v
"""

from __future__ import annotations

import sys

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

from storage import (
    database as task_store,
    remote_store,
)
from storage.agents import agent_store
from storage.files import recover_bin_store
from storage.pg import get_conn

USER = "user-manager"  # seeded by conftest._seed_users


def _count(table: str, col: str, val: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE {col} = %s", (val,)
        ).fetchone()
        return int(row["n"])


def _seed_agent_with_everything(slug: str) -> str:
    """Create an agent plus one row in every table delete_agent must clear.
    Returns the chat_id."""
    agent_store.create_agent(slug, slug.replace("-", " ").title(), created_by=USER)

    # A personal remote-machine attachment (the reported bug).
    remote_store.create_remote_machine(
        f"machine-{slug}", "My Laptop", USER, pairing_scope="user",
    )
    remote_store.set_user_remote_target(USER, f"machine-{slug}", agent_slug=slug)

    # A dashboard chat (source_type='chat', the /chat URL) + a message + its
    # search row, AND a phone "conversation" (source_type='phone', what the
    # agent Conversations tab lists) — both live in `chats`, both must go.
    chat_id = f"chat-{slug}"
    task_store.create_chat(chat_id, USER, slug)
    task_store.create_chat(f"conv-{slug}", USER, slug, source_type="phone")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO chat_messages (chat_id, role, content, created_at) "
            "VALUES (%s, 'user', 'hi', '2026-01-01T00:00:00Z')",
            (chat_id,),
        )
        conn.execute(
            "INSERT INTO chat_search (chat_id, user_sub, agent, title) "
            "VALUES (%s, %s, %s, 'hi')",
            (chat_id, USER, slug),
        )
        # File-sync bookkeeping (no FKs).
        conn.execute(
            "INSERT INTO sync_state (machine_id, agent_slug, rel_path, base_hash, updated_at) "
            "VALUES ('m', %s, 'workspace/a.txt', 'h', '2026-01-01T00:00:00Z')",
            (slug,),
        )
        conn.execute(
            "INSERT INTO file_tombstones (agent_slug, rel_path, deleted_at_mtime, deleted_at, expires_at) "
            "VALUES (%s, 'workspace/b.txt', 0, '2026-01-01T00:00:00Z', '2099-01-01T00:00:00Z')",
            (slug,),
        )
        conn.execute(
            "INSERT INTO file_author (agent_slug, rel_path, last_writer, updated_at) "
            "VALUES (%s, 'workspace/a.txt', %s, '2026-01-01T00:00:00Z')",
            (slug, USER),
        )
        # A recover-bin metadata row + its on-disk bytes.
        conn.execute(
            "INSERT INTO recover_bin (entry_id, agent_slug, rel_path, original_name, "
            "reason, scope, owner_sub, binned_at, file_hash, size, expires_at) "
            "VALUES (%s, %s, 'workspace/a.txt', 'a.txt', 'deleted', 'shared', '', "
            "'2026-01-01T00:00:00Z', 'h', 3, '2099-01-01T00:00:00Z')",
            (f"entry-{slug}", slug),
        )
        conn.commit()
    entry_dir = recover_bin_store._entry_path(slug, f"entry-{slug}").parent
    entry_dir.mkdir(parents=True, exist_ok=True)
    (entry_dir / f"entry-{slug}").write_bytes(b"abc")
    return chat_id


def _seed_rows_naming(slug: str, *, other: str) -> None:
    """A library merge base ``slug`` reads, one it serves and a document's
    stored base, and the same three for ``other``."""
    with get_conn() as conn:
        for agent in (slug, other):
            conn.execute(
                "INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, updated_at) "
                "VALUES (%s, 'some-source', 'notes.md', 'h', '2026-01-01T00:00:00Z')", (agent,))
            conn.execute(
                "INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, updated_at) "
                "VALUES ('some-reader', %s, 'notes.md', 'h', '2026-01-01T00:00:00Z')", (agent,))
            conn.execute("INSERT INTO wopi_document_bases (file_id, agent) VALUES (%s, %s)",
                         (f"doc-{agent}", agent))
        conn.commit()


class TestDeleteAgentCleanup:
    def test_a_deleted_agent_leaves_no_merge_base(self, temp_db):
        """A new agent of the same name starts with no library merge base,
        read or served, and no document base of the one deleted; another
        agent's rows stay."""
        slug, other = "doomed-merger", "kept-merger"
        agent_store.create_agent(slug, "Doomed Merger", created_by=USER)
        _seed_rows_naming(slug, other=other)
        assert agent_store.delete_agent(slug) is True
        for table, col in (("library_mirror_state", "consumer_agent"), ("library_mirror_state", "source_agent"),
                           ("wopi_document_bases", "agent")):
            assert _count(table, col, slug) == 0, table
            assert _count(table, col, other) == 1, table

    def test_the_one_time_step_that_fails_leaves_everything_as_it_was(self, temp_db):
        """The merge bases' one-time step that fails rolls back to its own
        savepoint: the start's transaction still answers, no flag is written,
        and the next start takes the rows and writes it."""
        from storage import database as db, schema
        flag = "deleted_agents_merge_bases"
        with get_conn() as conn:
            conn.execute("DELETE FROM platform_settings WHERE key = %s", (flag,))
            conn.execute(
                "INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, updated_at) "
                "VALUES ('gone-reader', 'gone-source', 'a.md', 'h', '2026-01-01T00:00:00Z')")
            conn.execute("ALTER TABLE library_mirror_state RENAME TO library_mirror_state_away")
            schema._drop_deleted_agents_merge_bases(conn)
            assert conn.execute("SELECT 1 AS ok").fetchone() is not None
            assert conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (flag,)).fetchone() is None
            conn.execute("ALTER TABLE library_mirror_state_away RENAME TO library_mirror_state")
            schema._drop_deleted_agents_merge_bases(conn)
            conn.commit()
        assert _count("library_mirror_state", "consumer_agent", "gone-reader") == 0
        assert db.get_platform_setting(flag) == "done"

    def test_delete_removes_all_agent_data(self, temp_db):
        slug = "doomed-agent"
        chat_id = _seed_agent_with_everything(slug)

        # Sanity: everything is present before the delete.
        assert agent_store.agent_exists(slug)
        assert _count("chats", "agent", slug) == 2  # dashboard chat + phone conversation
        assert _count("chat_messages", "chat_id", chat_id) == 1
        assert _count("chat_search", "agent", slug) == 1
        assert _count("user_remote_targets", "agent_slug", slug) == 1
        assert _count("sync_state", "agent_slug", slug) == 1
        assert _count("file_tombstones", "agent_slug", slug) == 1
        assert _count("file_author", "agent_slug", slug) == 1
        assert _count("recover_bin", "agent_slug", slug) == 1

        assert agent_store.delete_agent(slug) is True

        # The agent and every dependent row are gone.
        assert not agent_store.agent_exists(slug)
        assert _count("chats", "agent", slug) == 0
        assert _count("chat_messages", "chat_id", chat_id) == 0  # FK cascade
        assert _count("chat_search", "agent", slug) == 0
        assert _count("user_remote_targets", "agent_slug", slug) == 0
        assert _count("sync_state", "agent_slug", slug) == 0
        assert _count("file_tombstones", "agent_slug", slug) == 0
        assert _count("file_author", "agent_slug", slug) == 0
        assert _count("recover_bin", "agent_slug", slug) == 0

    def test_delete_agent_sets_its_timeouts_first(self, temp_db, monkeypatch):
        """The teardown runs about 35 DELETEs in one transaction: it lifts
        the pool's 300 s statement timeout (a large agent must never be cut
        halfway) and bounds a lock wait, both LOCAL to the transaction."""
        import contextlib
        slug = "zz-delete-timeouts"
        _seed_agent_with_everything(slug)
        seen: list[str] = []
        real_get_conn = agent_store.get_conn

        @contextlib.contextmanager
        def recording_conn():
            with real_get_conn() as conn:
                class _Conn:
                    def execute(self, query, params=None, **kw):
                        seen.append(query)
                        return conn.execute(query, params, **kw)

                    def __getattr__(self, name):
                        return getattr(conn, name)
                yield _Conn()

        monkeypatch.setattr(agent_store, "get_conn", recording_conn)
        assert agent_store.delete_agent(slug) is True
        assert seen[0] == "SET LOCAL statement_timeout = '30min'"
        assert seen[1] == "SET LOCAL lock_timeout = '60s'"
        assert not agent_store.agent_exists(slug)
        assert _count("task_runs", "agent", slug) == 0

    def test_reinstall_same_slug_has_no_stale_remote_target(self, temp_db):
        """The headline bug: a personal remote machine must NOT survive a
        delete + reinstall of the same slug."""
        slug = "personal-assistant-lite"
        _seed_agent_with_everything(slug)
        assert remote_store.get_user_remote_target(USER, slug) is not None

        agent_store.delete_agent(slug)
        # Reinstall the same slug — it must come back unattached.
        agent_store.create_agent(slug, "Personal Assistant Lite", created_by=USER)
        assert remote_store.get_user_remote_target(USER, slug) is None

    def test_remove_agent_files_clears_recover_bin_dir(self, temp_db):
        import config

        slug = "binny"
        d = config.RECOVER_BIN_DIR / slug
        d.mkdir(parents=True, exist_ok=True)
        (d / "x").write_bytes(b"x")
        assert d.exists()

        recover_bin_store.remove_agent_files(slug)
        assert not d.exists()

    def test_remove_agent_files_is_noop_when_absent(self, temp_db):
        # Must not raise when an agent never had a recover-bin tree.
        recover_bin_store.remove_agent_files("never-existed")

    def test_delete_clears_keys_runs_and_usage(self, temp_db):
        slug = "ledgered-agent"
        agent_store.create_agent(slug, "Ledgered", created_by=USER)
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO agent_api_keys (id, agent, name, key_hash, prefix, "
                "created_by, created_at) VALUES ('k1', %s, 'k', 'h', 'oto_', %s, "
                "'2026-01-01T00:00:00Z')",
                (slug, USER),
            )
            conn.execute(
                "INSERT INTO task_runs (id, task_id, agent, trigger_type, status) "
                "VALUES ('r1', 't1', %s, 'manual', 'completed')",
                (slug,),
            )
            conn.execute(
                "INSERT INTO usage_records (agent, scope, source_type, created_at) "
                "VALUES (%s, 'agent', 'chat', '2026-01-01T00:00:00Z')",
                (slug,),
            )
            conn.commit()
        assert _count("agent_api_keys", "agent", slug) == 1
        assert _count("task_runs", "agent", slug) == 1
        assert _count("usage_records", "agent", slug) == 1

        agent_store.delete_agent(slug)
        assert _count("agent_api_keys", "agent", slug) == 0
        assert _count("task_runs", "agent", slug) == 0
        assert _count("usage_records", "agent", slug) == 0

    def test_phone_route_is_detached_not_deleted(self, temp_db):
        """Telephony routes survive agent deletion — the agent is just detached
        and the route parked, so the admin keeps the DID/PBX provisioning."""
        from storage.phone import phone_route_store, phone_server_store

        slug = "phone-agent"
        agent_store.create_agent(slug, "Phone Agent", created_by=USER)
        server = phone_server_store.create_server(
            {"name": "PBX", "adapter_type": "asterisk_manual"}
        )
        route = phone_route_store.create_route({
            "direction": "inbound", "name": "Front desk",
            "agent": slug, "phone_server_id": server["id"],
        })
        assert route["agent"] == slug and route["enabled"] is True

        agent_store.delete_agent(slug)

        got = phone_route_store.get_route(route["id"])
        assert got is not None, "the telephony route must survive agent deletion"
        assert got["agent"] == "", "the deleted agent must be detached from the route"
        assert got["enabled"] is False, "a detached route is parked until reassigned"


# Tables that INTENTIONALLY keep their rows after a delete. Each must stay
# justified — anything not here (and not detached) has to be cleaned by
# delete_agent.
_KEEP_AFTER_DELETE = {
    # Project IDs are tombstoned (never reused) by storage_quota.reclaim_agent.
    "storage_quota_projects",
    # Shared multi-agent meeting transcript — not owned by any single agent, so
    # deleting one participant must not erase the others' shared history.
    "meeting_turns",
    # Call-log rows are historical records; ``agent`` is a display snapshot
    # (like ``route_name``), not a live reference — the admin's call history
    # must survive an agent deletion. Rows age out via 30-day retention.
    "phone_call_log",
    # A report of an agent's reply: ``agent`` is a display record (who spoke).
    # It outlives its chat (``chat_id`` set NULL) so the admins keep it after
    # the agent goes, and the retention sweep deletes it a year after it was
    # filed.
    "reply_reports",
    # What a person's API key made: ``agent`` is a display record in the list
    # its revocation shows, and the key and its rows go with the person.
    "user_api_key_created",
}


class TestDeleteCoverageIsComplete:
    """Guard against re-introducing the orphan bug: EVERY table with an
    agent/agent_name/agent_slug column (and the shares table's
    grantee_agent/placed_agent) must be handled on agent delete —
    either deleted by ``delete_agent``, cascaded via an agents-FK, or on the
    documented keep-list. A new table that forgets this fails here."""

    def test_no_agent_referencing_table_is_unhandled(self, temp_db):
        import inspect

        delete_src = inspect.getsource(agent_store.delete_agent)

        with get_conn() as conn:
            cols = conn.execute(
                """SELECT table_name, column_name
                   FROM information_schema.columns
                   WHERE table_schema = 'public'
                     AND column_name IN ('agent', 'agent_name', 'agent_slug',
                                         'grantee_agent', 'placed_agent')"""
            ).fetchall()
            # Tables whose agents-FK is ON DELETE CASCADE (handled implicitly by
            # the final ``DELETE FROM agents``).
            fk = conn.execute(
                """SELECT cl.relname AS table_name
                   FROM pg_constraint con
                   JOIN pg_class cl  ON cl.oid  = con.conrelid
                   JOIN pg_class ref ON ref.oid = con.confrelid
                   WHERE con.contype = 'f'
                     AND ref.relname = 'agents'
                     AND con.confdeltype = 'c'"""
            ).fetchall()
        cascading = {r["table_name"] for r in fk}

        unhandled = []
        for r in cols:
            t = r["table_name"]
            if t in _KEEP_AFTER_DELETE or t in cascading:
                continue
            # Handled = the row is deleted OR the agent is detached (UPDATE …).
            if (f"DELETE FROM {t} " in delete_src
                    or f"DELETE FROM {t}\n" in delete_src
                    or f"UPDATE {t} " in delete_src):
                continue
            unhandled.append(f"{t}.{r['column_name']}")

        assert not unhandled, (
            "agent-referencing tables not handled on delete (add a DELETE/UPDATE to "
            "agent_store.delete_agent, an agents-FK ON DELETE CASCADE, or justify "
            f"+ add to _KEEP_AFTER_DELETE): {sorted(set(unhandled))}"
        )
