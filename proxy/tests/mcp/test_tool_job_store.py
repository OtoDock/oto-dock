"""The tool job store (storage/mcp/tool_job_store.py): a job ends once, a
hand-on and a stop race on one row, the count is guarded once, a chat's read
answers the badge alone, and the table's arrival on an existing database."""

import uuid

from storage import database as task_store, schema
from storage.mcp import tool_job_store as store
from storage.pg import get_conn


def _job(**kw) -> dict:
    job = {"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": "studio", "mcp": "video-gen-mcp",
           "tool": "generate_video", "title": "Seedance 2.5 clip, 10 seconds", "chat_id": "chat-1",
           "session_id": "sess-1", "person": "ana", "arguments": {"prompt": "a harbour at dawn"},
           "owner": {"user_sub": "ana", "agent": "studio", "scope": "user"}}
    job.update(kw)
    return store.create(job)


def test_a_2_0_database_takes_the_job_store():
    """A database from 2.0 has no table: the boot's schema makes it, and an
    existing chat is untouched."""
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "ana", "studio")
    with get_conn() as conn:
        conn.execute("DROP TABLE tool_jobs")
        conn.commit()
    with get_conn() as conn:
        schema.init_schema(conn)
        conn.commit()
    row = _job(chat_id=cid)
    assert store.get(row["id"])["state"] == store.CALLING
    assert task_store.get_chat(cid) is not None


def test_a_job_ends_once():
    job = _job()
    first = store.end(job["id"], store.DONE, answer="Saved to: clip.mp4")
    assert first is not None and first["state"] == store.DONE and first["ended_at"]
    assert store.end(job["id"], store.LOST) is None
    assert store.get(job["id"])["state"] == store.DONE


def test_a_stop_asked_first_wins_over_the_hand_on():
    job = _job()
    assert store.ask(job["id"], store.ASK_STOP, "ana", only_calling=True) is True
    assert store.hand_on(job["id"]) is False
    assert store.get(job["id"])["state"] == store.CALLING


def test_a_hand_on_first_leaves_a_replys_stop_out():
    job = _job()
    assert store.hand_on(job["id"]) is True
    assert store.ask(job["id"], store.ASK_STOP, "ana", only_calling=True) is False
    assert store.get(job["id"])["asked"] == ""
    assert store.ask(job["id"], store.ASK_CANCEL, "nikos") is True
    assert store.get(job["id"])["asked_by"] == "nikos"


def test_the_count_is_guarded_once():
    job = _job()
    assert store.mark_counted(job["id"]) is True
    assert store.mark_counted(job["id"]) is False


def test_a_chats_read_answers_the_badge_alone():
    job = _job(chat_id="chat-2")
    assert store.running_in_chat("chat-2") == []        # a job shows from its first beat
    store.beat(job["id"], fraction=0.1)
    rows = store.running_in_chat("chat-2")
    assert len(rows) == 1
    assert set(rows[0]) == set(store.BADGE_FIELDS)
    store.ask(job["id"], store.ASK_CANCEL, "ana")
    assert store.running_in_chat("chat-2") == []        # and leaves it at a stop or a cancel


def test_a_beat_keeps_the_tools_texts_to_their_lengths_and_ends_nothing():
    job = _job(title="t" * 500)
    assert len(store.get(job["id"])["title"]) == store.TITLE_MAX
    after = store.beat(job["id"], fraction=1.7, message="m" * 900, note="n" * 900)
    assert after["fraction"] == 1.0
    assert len(after["message"]) == store.MESSAGE_MAX and len(after["note"]) == store.NOTE_MAX
    store.end(job["id"], store.DONE)
    assert store.beat(job["id"], fraction=0.5) is None


def test_a_deleted_chats_jobs_go_with_its_rows():
    gone, kept = str(uuid.uuid4()), str(uuid.uuid4())
    task_store.create_chat(gone, "ana", "studio")
    task_store.create_chat(kept, "ana", "studio")
    ended = _job(chat_id=gone)
    store.end(ended["id"], store.DONE, answer="Saved to: clip.mp4")
    _job(chat_id=gone)
    _job(chat_id=kept)
    assert task_store.delete_chat_bound(gone)[0]
    assert store.get(ended["id"]) is None
    assert [r["chat_id"] for r in store.running()] == [kept]


def test_a_deleted_persons_jobs_and_presses_go_with_them():
    from storage.identity import db_users
    _job(person="ana")
    _job(kind=store.KIND_PRESS, person="", presser="ana", chat_id="", app_id="app-1")
    _job(person="maria")
    db_users.delete_user("ana")
    assert [r["person"] for r in store.running()] == ["maria"]
