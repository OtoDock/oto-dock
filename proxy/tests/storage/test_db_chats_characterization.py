"""Characterization of the chat store's lists and side tables in
``storage/chat/db_chats.py``, called through ``storage.database`` on a
seeded database: the sidebar's lists with their pages and order, the
full-text searches over a set of queries, a chat's pending wakes, the
messages queued behind a running turn, what the retention sweeps read and
flag, media tokens and chat plans. A module split moves these bodies and
every answer stays the same. Serial ids show as the labels the test gives
them and clock values the code stamps as ``<clock>``; the fixture's own
times stay. A later change of an answer records the golden again and says why.
"""
import json
import re

import pytest

from storage import database as db
from storage.chat import chat_pins, search_anchor
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden
from tests.tasks._run_rows import set_status

AGENT = "agent-char"
ELSE = "agent-else"
OWNER = "user-viewer"
OTHER = "user-viewer2"
POOL = f"agent::{AGENT}"
TASK_OWNER = f"task::{AGENT}"

OLD = "2026-09-01T00:00:00+00:00"
CUTOFF = "2026-10-15T00:00:00+00:00"
FRESH = "2026-11-01T00:00:00+00:00"
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")
_FIXED = {OLD, CUTOFF, FRESH}

LIST_KEYS = ("id", "user_sub", "agent", "title", "updated_at", "last_response_at", "unread")
RUN_KEYS = ("run_id", "run_status", "run_task_type", "task_id", "run_scope", "run_created_by",
            "task_name", "task_created_by", "task_scope")
MATCH_KEYS = ("match_message_id", "match_snippet")


def _at(i: int) -> str:
    stamp = f"2026-10-01T10:00:{i:02d}+00:00"
    _FIXED.add(stamp)
    return stamp


@pytest.fixture(autouse=True)
def _anchor_time(monkeypatch):
    """The search's anchor pass stops at a time budget and a per-lookup
    timeout: generous here, so a loaded machine never drops an anchor."""
    monkeypatch.setattr(search_anchor, "_BUDGET_S", 60.0)
    monkeypatch.setattr(search_anchor, "_LOOKUP_TIMEOUT_MS", 30_000)


class _Ids:
    """Serial ids as labels: the name a test gave one, else ``<kind-N>`` in
    the order first seen."""

    def __init__(self):
        self.names: dict[tuple[str, int], str] = {}

    def name(self, kind: str, value, label: str = "") -> str | None:
        if value is None:
            return None
        key = (kind, value)
        if key not in self.names:
            seen = sum(1 for k in self.names if k[0] == kind)
            self.names[key] = label or f"<{kind}-{seen + 1}>"
        return self.names[key]


def _clean(value):
    """Clock values the code stamped as ``<clock>``; the fixture's own stay."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, str) and value not in _FIXED and _STAMP.match(value):
        return "<clock>"
    return value


def _ask(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001  # a raise is an answer the golden records
        return {"raised": type(e).__name__, "message": str(e)}


def _set(chat_id: str, **cols) -> None:
    """Columns of a chat row written as they are (no ``updated_at`` bump)."""
    with get_conn() as conn:
        conn.execute(f"UPDATE chats SET {', '.join(f'{k}=%s' for k in cols)} WHERE id=%s",
                     (*cols.values(), chat_id))
        conn.commit()


def _read(chat_id: str, user_sub: str, at: str) -> None:
    with get_conn() as conn:
        conn.execute("INSERT INTO chat_reads (chat_id, user_sub, last_read_at) VALUES (%s, %s, %s)",
                     (chat_id, user_sub, at))
        conn.commit()


def _chat(ids: _Ids, chat_id: str, owner: str, at: str, *, agent: str = AGENT, title: str = "",
          texts: tuple = (), response: str | None = None, source_type: str = "chat") -> None:
    db.create_chat(chat_id, owner, agent, source_type=source_type, title=title)
    for n, (role, text) in enumerate(texts, 1):
        ids.name("msg", db.add_chat_message(chat_id, role, text), f"{chat_id}#{n}")
    if not texts:
        db.rebuild_chat_search(chat_id)
    _set(chat_id, updated_at=at, last_response_at=response)


def _run(run_id: str, chat_id: str, *, task_id: str, scope: str, created_by: str,
         status: str = "completed", started: str = "2026-10-01T09:00:00+00:00") -> None:
    db.create_run(run_id, task_id, AGENT, "schedule", None, "p", task_type="one_time",
                  scope=scope, created_by=created_by)
    set_status(run_id, status=status, chat_id=chat_id, started_at=started)


def _seed_sidebar() -> _Ids:
    """A person's chats, a shared pool's, task runs, and their reads, pins
    and search rows."""
    ids = _Ids()
    _chat(ids, "c-alpha", OWNER, _at(1), title="Alpha budget review", response=_at(1), texts=(
        ("user", "Please draft the config.env changes for release 1.8.0"),
        ("assistant", "Done: config.env now sets PORT; see dashboard_warmup.py as well.")))
    _chat(ids, "c-beta", OWNER, _at(2), title="Beta notes", response=_at(2), texts=(
        ("user", "What's the budget for Q3?"), ("assistant", "The budget is 40k for Q3.")))
    _chat(ids, "c-gamma", OWNER, _at(3), title="Gamma", texts=(
        ("user", "a path with quote's and a back\\slash: C:\\work\\x"),))
    _chat(ids, "c-delta", OWNER, _at(3), title="Delta budget", response=_at(3))
    _chat(ids, "c-pinned", OWNER, _at(4), title="Pinned", texts=(("user", "the pinned budget item"),))
    _chat(ids, "c-elsewhere", OWNER, _at(5), agent=ELSE, title="Elsewhere", response=_at(5),
          texts=(("user", "budget elsewhere"),))
    _chat(ids, "c-theirs", OTHER, _at(6), title="Theirs", response=_at(6),
          texts=(("user", "their budget"),))
    _chat(ids, "p-plain", POOL, _at(1), title="Pool plain", response=_at(4),
          texts=(("user", "pool budget"),))
    _chat(ids, "p-worker", POOL, _at(2), title="Pool worker", texts=(("user", "worker budget"),))
    _run("run-worker", "p-worker", task_id="t-worker", scope="agent", created_by="")
    _read("c-beta", OWNER, _at(3))      # read after its reply
    _read("c-delta", OWNER, _at(2))     # read before its reply
    _read("c-delta", OTHER, _at(9))     # another identity's read
    chat_pins.pin(OWNER, "c-pinned")
    chat_pins.pin(OWNER, "c-gamma")

    db.create_dynamic_task("t-named", AGENT, "Morning roundup", "p", "cli", "one_time",
                           None, None, None, 600, OWNER, scope="user")
    _chat(ids, "task-r1", OWNER, _at(7), response=_at(7),
          texts=(("user", "Nightly budget digest for the team"),))
    _run("r1a", "task-r1", task_id="t-named", scope="user", created_by=OWNER)
    _run("r1b", "task-r1", task_id="t-named", scope="user", created_by=OWNER, status="failed",
         started="2026-10-01T09:30:00+00:00")
    _chat(ids, "task-r2", TASK_OWNER, _at(8), texts=(("user", "Agent budget sweep"),))
    _run("r2", "task-r2", task_id="t-gone", scope="agent", created_by=OTHER)
    _chat(ids, "task-r3", OTHER, _at(9), texts=(("user", "Their budget report"),))
    _run("r3", "task-r3", task_id="t-gone", scope="user", created_by=OTHER)
    _chat(ids, "task-r4", OWNER, _at(9), texts=(("user", "Own budget check"),))
    _run("r4", "task-r4", task_id="t-named", scope="user", created_by=OWNER)
    _chat(ids, "c-sourced", TASK_OWNER, _at(10), source_type="task",
          texts=(("user", "Sourced budget run"),))
    _run("r5", "c-sourced", task_id="t-named", scope="agent", created_by=OWNER)
    _chat(ids, "task-norun", OWNER, _at(11), texts=(("user", "Orphan budget"),))
    return ids


def _rows(rows: list[dict], keys: tuple, ids: _Ids) -> list[dict]:
    out = []
    for r in rows:
        row = {k: r[k] for k in keys if k in r}
        if "match_message_id" in row:
            row["match_message_id"] = ids.name("msg", row["match_message_id"])
        out.append(_clean(row))
    return out


def _pages(read, size: int) -> list[list[str]]:
    """The pages a sidebar reads, each after the last row's cursor."""
    pages, before = [], None
    while True:
        rows = read(size, before)
        pages.append([r["id"] for r in rows])
        if len(rows) < size:
            return pages
        before = (rows[-1]["updated_at"], rows[-1]["id"])


def test_the_chat_list():
    ids = _seed_sidebar()
    asks = {
        "the owner on the agent": dict(user_sub=OWNER, agent=AGENT),
        "the owner on every agent": dict(user_sub=OWNER),
        "the owner, one row": dict(user_sub=OWNER, agent=AGENT, limit=1),
        "the owner, after a tied row": dict(user_sub=OWNER, agent=AGENT, before=(_at(3), "c-delta")),
        "the owner, pinned": dict(user_sub=OWNER, agent=AGENT, pinned_by=OWNER),
        "the owner, pinned by another": dict(user_sub=OWNER, agent=AGENT, pinned_by=OTHER),
        "the owner, below the editor": dict(user_sub=OWNER, agent=AGENT, hide_agent_runs=True),
        "the pool": dict(user_sub=POOL, agent=AGENT),
        "the pool, below the editor": dict(user_sub=POOL, agent=AGENT, hide_agent_runs=True),
        "the pool, after a cursor": dict(user_sub=POOL, agent=AGENT, before=(_at(2), "p-worker")),
        "a task owner": dict(user_sub=TASK_OWNER, agent=AGENT),
        "nobody's": dict(user_sub="user-nobody", agent=AGENT),
    }
    got = {name: _rows(db.list_chats(**kw), LIST_KEYS, ids) for name, kw in asks.items()}
    got["the owner on every agent, pages of two"] = _pages(
        lambda n, b: db.list_chats(OWNER, limit=n, before=b), 2)
    check_golden("db-chats/list-chats", got)


def test_the_task_list():
    ids = _seed_sidebar()
    keys = ("id", "user_sub", "title", "updated_at", "unread", *RUN_KEYS)
    asks = {
        "every run (a service)": dict(agent=AGENT),
        "the owner": dict(agent=AGENT, scope_user_sub=OWNER),
        "the owner, own runs only": dict(agent=AGENT, scope_user_sub=OWNER, own_only=True),
        "another person": dict(agent=AGENT, scope_user_sub=OTHER),
        "another person, own runs only": dict(agent=AGENT, scope_user_sub=OTHER, own_only=True),
        "after a tied row": dict(agent=AGENT, before=(_at(9), "task-r4")),
        "one row": dict(agent=AGENT, limit=1),
        "another agent": dict(agent=ELSE),
    }
    got = {name: _rows(db.list_task_chats(**kw), keys, ids) for name, kw in asks.items()}
    got["every run, pages of two"] = _pages(lambda n, b: db.list_task_chats(AGENT, limit=n, before=b), 2)
    check_golden("db-chats/list-task-chats", got)


def test_the_unread_finished_chats():
    ids = _seed_sidebar()
    asks = {
        "since the start": dict(since=_at(0)),
        "since a reply's own time": dict(since=_at(3)),
        "two rows": dict(since=_at(0), limit=2),
        "since after every reply": dict(since=_at(30)),
    }
    got = {name: _rows(db.list_unread_finished_chats(**kw), LIST_KEYS, ids) for name, kw in asks.items()}
    check_golden("db-chats/list-unread-finished", got)


QUERIES = {
    "a word": "budget",
    "a prefix": "budg",
    "two words": "budget 40k",
    "a dotted token": "config.env",
    "a version": "1.8.0",
    "a word the parser splits": "dashboard_warmup",
    "a word in a title only": "delta",
    "a stop word": "the",
    "blank": "   ",
    "a quote": "quote's",
    "a backslash": "back\\slash",
    "punctuation around a word": "(budget)!",
    "no match": "zebra",
    "a long paste cut at a word": "alpha " * 33 + "zzzzzzzzzz",
    "a long single word": "x" * 250,
}


def test_the_chat_search():
    ids = _seed_sidebar()
    keys = ("id", "title", "updated_at", "unread", *MATCH_KEYS)
    got = {name: _rows(db.search_chats(OWNER, AGENT, q), keys, ids) for name, q in QUERIES.items()}
    options = {
        "one row": dict(user_sub=OWNER, agent=AGENT, query="budget", limit=1),
        "pinned": dict(user_sub=OWNER, agent=AGENT, query="budget", pinned_by=OWNER),
        "pinned by another": dict(user_sub=OWNER, agent=AGENT, query="budget", pinned_by=OTHER),
        "the pool": dict(user_sub=POOL, agent=AGENT, query="budget"),
        "the pool, below the editor": dict(user_sub=POOL, agent=AGENT, query="budget",
                                           hide_agent_runs=True),
        "another person": dict(user_sub=OTHER, agent=AGENT, query="budget"),
        "another agent": dict(user_sub=OWNER, agent=ELSE, query="budget"),
        "a task owner": dict(user_sub=TASK_OWNER, agent=AGENT, query="budget"),
    }
    got.update({f"budget, {name}": _rows(db.search_chats(**kw), keys, ids) for name, kw in options.items()})
    check_golden("db-chats/search-chats", got)


def test_the_task_search():
    ids = _seed_sidebar()
    keys = ("id", "title", "updated_at", "unread", "run_id", "run_scope", "run_created_by", "task_name",
            *MATCH_KEYS)
    asks = {
        "a word, every run": dict(query="budget"),
        "a word, the owner": dict(query="budget", scope_user_sub=OWNER),
        "a word, the owner's own runs": dict(query="budget", scope_user_sub=OWNER, own_only=True),
        "a word, another person": dict(query="budget", scope_user_sub=OTHER),
        "a word, one row": dict(query="budget", limit=1),
        "a word of a stamped title": dict(query="nightly"),
        "a task's name is not searched": dict(query="roundup"),
        "a stop word": dict(query="the"),
        "a word of a chat": dict(query="pool"),
    }
    got = {name: _rows(db.search_task_chats(AGENT, **kw), keys, ids) for name, kw in asks.items()}
    got["another agent"] = _rows(db.search_task_chats(ELSE, "budget"), keys, ids)
    check_golden("db-chats/search-task-chats", got)


def _stored_wakes(*chat_ids: str) -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT id, pending_delegate_wake FROM chats WHERE id = ANY(%s)",
                            (list(chat_ids),)).fetchall()
    return {r["id"]: r["pending_delegate_wake"] for r in sorted(rows, key=lambda r: r["id"])}


@pytest.fixture
def wake_clock(monkeypatch):
    """A stored wake's ``since`` and this process's start, fixed."""
    from storage.chat import db_chat_wakes
    monkeypatch.setattr(db_chat_wakes, "_now", lambda: "2026-01-02T00:00:00+00:00")
    monkeypatch.setattr(db_chat_wakes, "_BOOT_AT", "2026-01-01T00:00:00+00:00")


@pytest.mark.usefixtures("wake_clock")
def test_appending_and_claiming_wakes():
    ids = _Ids()
    _chat(ids, "c-wake", OWNER, _at(1))
    raws = {
        "empty": "",
        "not json": "{not json",
        "an object": '{"prompt": "x"}',
        "mixed": json.dumps(["the 1.7.0 string", 5, None, {"prompt": ""}, {"person": "p"},
                             {"prompt": "a note", "person": None, "kind": "note", "cap": "editor"},
                             {"prompt": "another kind", "kind": "other", "by": OWNER, "cap": ""}]),
    }
    got: dict = {"wake_records": {name: db.wake_records(raw) for name, raw in raws.items()}}
    got["append"] = {
        "a missing chat": db.append_pending_delegate_wake("c-missing", "p"),
        "an empty prompt": db.append_pending_delegate_wake("c-wake", ""),
        "a wake as the owner": db.append_pending_delegate_wake("c-wake", "w1", person=OWNER, role="editor"),
        "a note": db.append_pending_delegate_wake("c-wake", "n1", by=OTHER, role="viewer", note=True),
        "a capped wake": db.append_pending_delegate_wake("c-wake", "w2", by=OTHER, role="manager",
                                                          cap="viewer"),
        "a wake as another": db.append_pending_delegate_wake("c-wake", "w3", person=OTHER),
        "a capped note": db.append_pending_delegate_wake("c-wake", "n2", person=OWNER, note=True,
                                                          cap="editor"),
    }
    got["stored"] = _stored_wakes("c-wake")
    steps = []

    def step(name, value):
        steps.append({"step": name, "answer": value, "stored": _stored_wakes("c-wake")["c-wake"]})

    step("the owner's wakes", db.claim_pending_wake_records("c-wake", take=lambda r: r["person"] == OWNER))
    step("the notes, those by another", db.claim_pending_notes("c-wake", take=lambda r: r["by"] == OTHER))
    step("the wakes as prompts", db.claim_pending_delegate_wake("c-wake"))
    step("the notes with the wakes", db.claim_pending_delegate_wake("c-wake", notes=True))
    step("nothing left", db.claim_pending_wake_records("c-wake", notes=True))
    step("a missing chat", db.claim_pending_wake_records("c-missing", notes=True))
    got["claims"] = steps
    check_golden("db-chats/wakes-claim", got)


@pytest.mark.usefixtures("wake_clock")
def test_the_wakes_of_a_person_and_the_sweeps_list():
    ids = _Ids()
    _chat(ids, "c-local", OWNER, _at(1))
    _chat(ids, "c-machine", OWNER, _at(2), agent=ELSE)
    _chat(ids, "c-unpinned", POOL, _at(3))
    _chat(ids, "c-notes", OWNER, _at(4))
    _chat(ids, "c-theirs", OTHER, _at(5))
    _chat(ids, "c-none", OWNER, _at(6))
    _set("c-local", session_id="sid-local")
    _set("c-machine", execution_target="machine-1", session_id="sid-machine")
    _set("c-unpinned", execution_target="", session_id="sid-unpinned")
    _set("c-theirs", execution_target="machine-2", session_id="sid-theirs")
    db.append_pending_delegate_wake("c-local", "l1", person=OWNER)
    db.append_pending_delegate_wake("c-local", "l2", person=OTHER)
    db.append_pending_delegate_wake("c-local", "l3", by=OWNER)
    db.append_pending_delegate_wake("c-machine", "m1", person=OWNER)
    db.append_pending_delegate_wake("c-unpinned", "u1", person=OTHER)
    db.append_pending_delegate_wake("c-notes", "n1", person=OWNER, note=True)
    db.append_pending_delegate_wake("c-theirs", "t1", person=OTHER, by=OTHER)
    every = ("c-local", "c-machine", "c-unpinned", "c-notes", "c-theirs", "c-none")

    def listed(*args):
        return sorted(db.list_chats_with_pending_wakes(*args), key=lambda r: r["id"])

    got = {
        "agents of": {who: db.pending_wake_agents_of(who) for who in (OWNER, OTHER, "user-nobody")},
        "listed": {
            "every machine": listed(),
            "machine-1 with an unpinned session": listed("machine-1", ["sid-unpinned"]),
            "machine-1": listed("machine-1"),
            "machine-2 by a session elsewhere": listed("machine-2", ["sid-local"]),
            "a machine with none": listed("machine-9"),
        },
    }
    drops = []
    for who, agents in ((OWNER, [ELSE]), (OWNER, None), (OWNER, None), (OTHER, []), (OTHER, [AGENT])):
        drops.append({"person": who, "agents": agents, "dropped": db.drop_pending_wakes_of(who, agents),
                      "stored": _stored_wakes(*every)})
    got["drops"] = drops
    got["listed after"] = listed()
    check_golden("db-chats/wakes-of-a-person", got)


def test_the_queued_input():
    ids = _Ids()
    _chat(ids, "c-machine", OWNER, _at(1))
    _chat(ids, "c-unpinned", POOL, _at(2))
    _chat(ids, "c-local", OWNER, _at(3))
    _set("c-machine", execution_target="machine-1")
    _set("c-unpinned", execution_target="", session_id="sid-unpinned")
    _set("c-local", session_id="sid-local")

    def queue_row(r):
        if r is None:
            return None
        return _clean({**r, "id": ids.name("queue", r["id"])} if "id" in r else r)

    def queue(chat_id):
        return [queue_row(r) for r in db.list_chat_input_queue(chat_id)]

    def enqueue(chat_id, qid, author, text, conn_id, **extra):
        return queue_row(db.enqueue_chat_input(
            chat_id, qid, author, text=text, cli_text=extra.get("cli_text", text),
            event_data=extra.get("event_data", ""), images=extra.get("images", ""), origin_conn=conn_id))

    got: dict = {"enqueue": [
        enqueue("c-machine", "q1", OWNER, "first", "conn-1", cli_text="first (cli)",
                event_data='{"files": ["a.png"]}', images='["img-1"]'),
        enqueue("c-machine", "q2", OTHER, "second", "conn-2"),
        enqueue("c-unpinned", "q3", OWNER, "third", "conn-1"),
        enqueue("c-local", "q4", OTHER, "fourth", "conn-2"),
        enqueue("c-machine", "q1", OWNER, "first again", "conn-1"),
    ]}
    got["chats with queued input"] = db.chats_with_queued_input()
    got["queued chats of"] = {who: sorted(db.queued_chats_of(who), key=lambda r: r["id"])
                              for who in (OWNER, OTHER, "user-nobody")}
    got["the queue of c-machine"] = queue("c-machine")
    got["waiting on a machine"] = {
        "machine-1 with an unpinned session": db.list_chats_with_waiting_input("machine-1", ["sid-unpinned"]),
        "machine-1": db.list_chats_with_waiting_input("machine-1"),
        "local": db.list_chats_with_waiting_input("local"),
        "a machine with none": db.list_chats_with_waiting_input("machine-9", ["sid-none"]),
    }
    accepted = db.accept_chat_inputs("c-machine", [
        {"queue_id": "q1", "text": "first", "event_data": '{"files": ["a.png"]}', "author_sub": OWNER},
        {"queue_id": "", "text": "steered", "event_data": "", "author_sub": OTHER},
    ])
    got["accept"] = {
        "message ids": [ids.name("msg", i) for i in accepted],
        "nothing": db.accept_chat_inputs("c-machine", []),
        "the queue after": queue("c-machine"),
        "messages written": [_clean({**m, "id": ids.name("msg", m["id"])})
                             for m in db.get_chat_messages("c-machine")],
    }
    got["delete"] = {
        "one": queue_row(db.delete_chat_input("c-machine", "q2")),
        "the same again": queue_row(db.delete_chat_input("c-machine", "q2")),
        "with no person or connection": db.delete_chat_inputs_where(),
        "a chat alone": db.delete_chat_inputs_where(chat_id="c-local"),
        "a connection's": db.delete_chat_inputs_where(origin_conn="conn-1"),
    }
    enqueue("c-local", "q5", OWNER, "fifth", "conn-3")
    got["delete"]["a person's in one chat"] = db.delete_chat_inputs_where(chat_id="c-local", author_sub=OTHER)
    got["delete"]["a person's and a connection's"] = db.delete_chat_inputs_where(
        author_sub=OWNER, origin_conn="conn-9")
    got["chats with queued input after"] = db.chats_with_queued_input()
    got["the queue of c-local after"] = queue("c-local")
    check_golden("db-chats/queued-input", got)


def _seed_retention() -> None:
    rows = (
        ("r-claude-old", "claude-code-cli", {"session_id": "s-claude"}, OLD),
        ("r-codex-old", "codex-cli", {"codex_thread_id": "t-codex"}, OLD),
        ("r-direct-old", "direct-llm", {"session_id": "s-direct"}, OLD),
        ("r-default-old", "", {"session_id": "s-default"}, OLD),
        ("r-nosession-old", "claude-code-cli", {}, OLD),
        ("r-fresh", "claude-code-cli", {"session_id": "s-fresh", "codex_thread_id": "t-fresh"}, FRESH),
        ("r-shares-old-sid", "claude-code-cli", {"session_id": "s-claude"}, FRESH),
        ("r-remote-old", "claude-code-cli", {"session_id": "s-remote", "execution_target": "machine-1"}, OLD),
        ("r-remote-direct", "direct-llm", {"session_id": "s-rdirect", "execution_target": "machine-1"}, OLD),
        ("r-remote-fresh", "codex-cli", {"codex_thread_id": "t-remote", "execution_target": "machine-2"},
         FRESH),
        ("r-unpinned-old", "claude-code-cli", {"session_id": "s-unpinned", "execution_target": ""}, OLD),
        ("r-compute-old", "claude-code-cli", {"session_id": "s-compute", "compute_machine": "compute-1"}, OLD),
    )
    for cid, path, cols, at in rows:
        db.create_chat(cid, OWNER, AGENT, execution_path=path)
        _set(cid, **cols, updated_at=at)
    for cid, owner, at in (("r-phone-old", "phone", OLD), ("r-phone-fresh", "phone", FRESH),
                           ("r-phone-person", OWNER, OLD)):
        db.create_chat(cid, owner, AGENT, source_type="phone")
        _set(cid, session_id=f"s-{cid}", updated_at=at)
    db.create_dynamic_task("t-continue", AGENT, "c", "p", "cli", "one_time", None, None, None, 600, OWNER,
                           continue_session="s-continue")
    db.create_dynamic_task("t-notify", AGENT, "n", "p", "cli", "one_time", None, None, None, 600, OWNER,
                           on_complete_session_id="s-notify", continue_session="")


def test_the_retention_candidates_and_flags():
    _seed_retention()

    def by_id(rows):
        return _clean(sorted(rows, key=lambda r: r["id"]))

    got = {
        "local, the API engine keeps no files": by_id(
            db.get_retention_candidate_chats(CUTOFF, fileless_paths=["direct-llm"])),
        "local, no engine skipped": by_id(db.get_retention_candidate_chats(CUTOFF, fileless_paths=[])),
        "remote, the API engine keeps no files": by_id(
            db.get_remote_retention_candidate_chats(CUTOFF, fileless_paths=["direct-llm"])),
        "remote, a later cutoff": by_id(
            db.get_remote_retention_candidate_chats("2026-12-01T00:00:00+00:00", fileless_paths=[])),
        "phone chats": _clean(db.get_phone_chats()),
        "phone chats untouched since the cutoff": _clean(db.get_phone_chats(CUTOFF)),
    }
    flagged = db.flag_chats_for_retention(["r-claude-old", "r-fresh", "r-missing", "r-codex-old"], CUTOFF)
    with get_conn() as conn:
        after = conn.execute(
            "SELECT id, session_id, codex_thread_id, pending_history_seed, last_turn_aborted, "
            "last_abort_graceful, context_used, updated_at FROM chats WHERE id = ANY(%s) ORDER BY id",
            (["r-claude-old", "r-fresh", "r-codex-old"],)).fetchall()
    got["flag"] = {
        "flagged": sorted(flagged),
        "nothing": db.flag_chats_for_retention([], CUTOFF),
        "the rows after": _clean([dict(r) for r in after]),
        "local candidates after": by_id(db.get_retention_candidate_chats(CUTOFF, fileless_paths=[])),
    }
    check_golden("db-chats/retention-candidates", got)


def test_the_session_refs():
    _seed_retention()
    sids, tids = db.get_protected_session_refs(CUTOFF)
    check_golden("db-chats/session-refs", {
        "by target": db.get_session_refs_by_target(),
        "protected since the cutoff": {"sessions": sids, "threads": tids},
        "protected since a later cutoff": list(db.get_protected_session_refs("2026-12-01T00:00:00+00:00")),
        "every ref": db.get_all_session_refs(),
    })


def test_the_media_tokens():
    ids = _Ids()
    _chat(ids, "c-media", OWNER, _at(1))
    _chat(ids, "c-other", OWNER, _at(2))
    tokens = {
        "tok-cache": dict(abs_path="cache/a.mp3", mime="audio/mpeg", media_kind="audio", chat_id="c-media",
                          session_id="sid-1", machine_id="machine-1", cache_owned=True,
                          origin_path="Desktop/a.mp3", owner_sub=OWNER, agent=AGENT),
        "tok-tree": dict(abs_path="tree/b.mp4", mime="video/mp4", media_kind="video", chat_id="c-media"),
        "tok-other-cache": dict(abs_path="cache/c.mp3", chat_id="c-other", cache_owned=True),
        "tok-expired-read": dict(abs_path="cache/d.mp3", expires_at="2000-01-01T00:00:00+00:00",
                                 cache_owned=True, session_id="sid-2", agent=AGENT),
        "tok-expired-chat": dict(abs_path="cache/e.mp3", expires_at="2001-01-01T00:00:00+00:00",
                                 chat_id="c-other", cache_owned=True, session_id="sid-3", agent=AGENT),
        "tok-expired-swept": dict(abs_path="cache/f.mp3", expires_at="2001-01-01T00:00:00+00:00"),
        "tok-future": dict(abs_path="cache/g.mp3", expires_at="2999-01-01T00:00:00+00:00"),
        "tok-malformed": dict(abs_path="cache/h.mp3", expires_at="not-a-date"),
        "tok-naive": dict(abs_path="cache/i.mp3", expires_at="2000-01-01T00:00:00"),
    }
    _FIXED.update(t["expires_at"] for t in tokens.values() if t.get("expires_at"))
    for token, kw in tokens.items():
        db.create_media_token(token, **kw)
    read = [t for t in tokens if t not in ("tok-expired-chat", "tok-expired-swept")]
    got: dict = {"read": {t: _clean(_ask(db.get_media_token, t)) for t in (*read, "tok-missing")}}
    db.update_media_token_path("tok-cache", "cache/a-transcoded.mp3")
    got["re-pointed"] = _clean(db.get_media_token("tok-cache"))
    db.update_media_token_path("tok-cache", "cache/a.ogg", mime="audio/ogg")
    got["re-pointed with a mime"] = _clean(db.get_media_token("tok-cache"))
    db.update_media_token_path("tok-missing", "cache/z.mp3")
    got["cache-owned of a chat"] = {c: sorted(db.get_cache_owned_media_for_chat(c), key=lambda r: r["abs_path"])
                                    for c in ("c-media", "c-other", "c-none")}
    got["sweep"] = sorted(db.sweep_expired_media_tokens(), key=lambda r: r["abs_path"])
    got["sweep again"] = db.sweep_expired_media_tokens()
    got["a swept token read"] = db.get_media_token("tok-expired-swept")
    with get_conn() as conn:
        got["tokens left"] = [r["token"] for r in conn.execute("SELECT token FROM media_tokens ORDER BY token")]
    check_golden("db-chats/media-tokens", got)


def test_the_chat_plans():
    ids = _Ids()
    _chat(ids, "c-plan", OWNER, _at(1))
    _chat(ids, "c-plan-two", OWNER, _at(2))

    def plan_id(value):
        return ids.name("plan", value)

    got: dict = {"add": [
        plan_id(db.add_chat_plan("c-plan", "plan-a.md", "v1")),
        plan_id(db.add_chat_plan("c-plan", "plan-b.md", "b", status="approved")),
        plan_id(db.add_chat_plan("c-plan", "plan-a.md", "v2", status="implementing")),
        plan_id(db.add_chat_plan("c-plan-two", "plan-a.md", "theirs")),
    ]}
    got["status"] = {
        "a plan": db.update_chat_plan_status("c-plan", "plan-b.md", "done"),
        "a missing plan": db.update_chat_plan_status("c-plan", "nope.md", "done"),
        "a missing chat": db.update_chat_plan_status("c-none", "plan-a.md", "done"),
    }
    got["plans"] = {c: [_clean({**p, "id": plan_id(p["id"])}) for p in db.get_chat_plans(c)]
                    for c in ("c-plan", "c-plan-two", "c-none")}
    got["held elsewhere"] = {
        f"{name} beside {chat or 'no chat'}": db.chat_plan_held_elsewhere(name, chat)
        for name, chat in (("plan-a.md", "c-plan"), ("plan-b.md", "c-plan"), ("plan-b.md", ""),
                           ("plan-b.md", "c-plan-two"), ("none.md", ""))
    }
    check_golden("db-chats/chat-plans", got)
