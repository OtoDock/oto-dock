"""The one end of a task run (``services/scheduler/run_end.py`` over
``db_tasks.end_run``).

One statement ends a live row, and of every writer that races to end it one
wins. Only the winner sends the stream's last frame, pages by the task's mode
and reports, page first. An end that is not the run's first (a finished run a
person's turn took up again) pages nobody and reports nothing. The nets of the
boot and the shutdown end many rows, tell each row's listeners, and page and
report nothing.
"""

from __future__ import annotations

import ast
import asyncio
import pathlib
import re
import threading

import pytest

from services.scheduler import run_end, shared
from storage import database as task_store
from storage.automation import db_tasks, run_status
from tests._paths import PROXY_DIR
from tests.tasks._run_rows import set_status

pytestmark = pytest.mark.usefixtures("temp_db")


def _run(run_id: str = "run-end-1", *, chat_id: str = "") -> str:
    task_store.create_run(run_id, "task-end", "agent-x", "manual", None, "do it")
    if chat_id:
        task_store.update_run(run_id, chat_id=chat_id)
    return run_id


def _task(mode: str = "auto", *, delegated: bool = False) -> shared.TaskDefinition:
    """``delegated``: the run's result goes to a delegator, so its end owes
    a report."""
    return shared.TaskDefinition(id="task-end", name="Count", agent="agent-x", prompt="count",
                                 scope="agent", notification_mode=mode,
                                 on_complete_agent="boss" if delegated else None,
                                 on_complete_prompt="{{output}}" if delegated else None)


@pytest.fixture
def pages(monkeypatch):
    """Every page the owner fires, by title."""
    from services.notifications import notification_manager
    titles: list[str] = []

    async def _record(**kw):
        titles.append(kw.get("title", ""))

    monkeypatch.setattr(notification_manager, "fire_notification", _record)
    return titles


async def _quiet() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class TestTheStatement:
    def test_a_live_run_ends_once(self):
        rid = _run()
        first = db_tasks.end_run(rid, run_status.COMPLETED, output_text="done")
        assert first is not None and first["first_end"] is True
        assert first["status"] == run_status.COMPLETED
        assert db_tasks.end_run(rid, run_status.FAILED, error_message="late") is None
        row = task_store.get_run(rid)
        assert row["status"] == run_status.COMPLETED and row["error_message"] in (None, "")

    def test_of_two_ends_at_once_one_wins(self):
        rid = _run()
        barrier = threading.Barrier(2)
        answers: list[object] = []

        def _end(status: str) -> None:
            barrier.wait()
            answers.append(db_tasks.end_run(rid, status, error_message=status))

        threads = [threading.Thread(target=_end, args=(s,))
                   for s in (run_status.FAILED, run_status.CANCELLED)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        won = [a for a in answers if a is not None]
        assert len(won) == 1
        assert task_store.get_run(rid)["status"] == won[0]["status"]

    def test_a_run_that_ended_before_is_no_first_end(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, completed_at="2026-01-01T00:00:00+00:00")
        set_status(rid, run_status.RUNNING)
        second = db_tasks.end_run(rid, run_status.CANCELLED)
        assert second is not None and second["first_end"] is False

    def test_a_second_end_writes_only_what_it_is_handed(self):
        rid = _run()
        stamp = "2026-01-01T00:00:00+00:00"
        db_tasks.end_run(rid, run_status.COMPLETED, completed_at=stamp, output_text="report")
        set_status(rid, run_status.RUNNING)
        db_tasks.end_run(rid, run_status.CANCELLED)
        row = task_store.get_run(rid)
        assert (row["status"], row["completed_at"], row["output_text"]) == (
            run_status.CANCELLED, stamp, "report")

    def test_an_end_names_an_end_and_its_columns(self):
        rid = _run()
        with pytest.raises(ValueError):
            db_tasks.end_run(rid, run_status.RUNNING)
        with pytest.raises(ValueError):
            db_tasks.end_run(rid, run_status.FAILED, prompt_text="x")
        assert task_store.get_run(rid)["status"] == run_status.PENDING

    def test_update_run_writes_no_status(self):
        rid = _run()
        with pytest.raises(TypeError):
            task_store.update_run(rid, status=run_status.COMPLETED)

    def test_a_round_opens_only_on_a_live_row(self):
        rid = _run()
        assert db_tasks.open_round(rid, started_at="t", chat_id="c1", session_id="s1")
        db_tasks.end_run(rid, run_status.CANCELLED)
        assert not db_tasks.open_round(rid, started_at="t2", chat_id="c2", session_id="s2")
        row = task_store.get_run(rid)
        assert (row["status"], row["session_id"]) == (run_status.CANCELLED, "s1")

    def test_an_apps_run_starts_only_on_a_live_row(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.FAILED, error_message="dead")
        assert not db_tasks.stamp_running(rid, started_at="t")
        assert task_store.get_run(rid)["status"] == run_status.FAILED

    def test_the_turns_close_ends_the_run_its_open_took_up(self):
        older, newer = _run("run-old", chat_id="task-c"), _run("run-new", chat_id="task-c")
        task_store.update_run(older, started_at="2026-01-01T00:00:00+00:00")
        task_store.update_run(newer, started_at="2026-01-02T00:00:00+00:00")
        for rid in (older, newer):
            db_tasks.end_run(rid, run_status.COMPLETED, completed_at="x")
        flipped = db_tasks.reopen_for_person_turn("task-c")
        assert flipped == newer
        assert task_store.get_run(newer)["status"] == run_status.RUNNING
        assert db_tasks.end_run(flipped, run_status.COMPLETED)["first_end"] is False

    def test_a_first_end_handed_no_time_writes_it(self):
        """So the end of a person's turn on the run later is never a first end."""
        rid = _run(chat_id="task-t")
        first = db_tasks.end_run(rid, run_status.COMPLETED)
        assert first["first_end"] is True and first["completed_at"]
        assert db_tasks.reopen_for_person_turn("task-t") == rid
        second = db_tasks.end_run(rid, run_status.COMPLETED)
        assert second["first_end"] is False and second["completed_at"] == first["completed_at"]

    def test_a_continue_finds_a_stopped_lanes_session(self):
        rid = _run()
        task_store.update_run(rid, session_id="s-lane", started_at="2026-01-01T00:00:00+00:00")
        db_tasks.end_run(rid, run_status.CANCELLED, error_message=run_end.STOPPED_BY_PERSON)
        assert db_tasks.get_task_session("task-end") == "s-lane"


class TestTheNets:
    def test_the_net_ends_every_live_row_but_the_kept_and_the_apps(self, monkeypatch):
        live, kept, done = _run("run-live"), _run("run-kept"), _run("run-done")
        db_tasks.end_run(done, run_status.COMPLETED, completed_at="x")
        task_store.create_run("run-app", "task-app", "agent-x", "manual", None, "", task_type="app")
        told: list[tuple[str, str]] = []
        monkeypatch.setattr(db_tasks, "_run_finished_hooks", [lambda r, s: told.append((r, s))])
        assert run_end.end_many("cut", exclude_ids=[kept]) == 1
        assert task_store.get_run(live)["status"] == run_status.FAILED
        assert task_store.get_run(live)["error_message"] == "cut"
        assert task_store.get_run(kept)["status"] == run_status.PENDING
        assert task_store.get_run("run-app")["status"] == run_status.PENDING
        assert told == [(live, run_status.FAILED)]

    def test_the_net_leaves_a_taken_up_run_at_its_word(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, completed_at="2026-01-01T00:00:00+00:00")
        set_status(rid, run_status.RUNNING)
        run_end.end_many("cut")
        row = task_store.get_run(rid)
        assert (row["status"], row["completed_at"]) == (run_status.COMPLETED,
                                                         "2026-01-01T00:00:00+00:00")


@pytest.mark.asyncio
class TestTheOwner:
    @pytest.mark.parametrize(("ending", "mode", "title"), [
        (run_end.finished(), "auto", "Task Complete: Count"),
        (run_end.finished(), "manual", None),
        (run_end.stopped_by_person(), "auto", None),
        (run_end.stopped_by_person(), "manual", None),
        (run_end.failed("boom"), "auto", "Task failed: Count"),
        (run_end.failed("boom"), "manual", "Task failed: Count"),
        (run_end.failed("boom"), "none", None),
        (run_end.engine("limit", "usage limit"), "manual", "Task stopped, usage limit: Count"),
        (run_end.refused("Agent usage limit exceeded"), "auto", None),
    ])
    async def test_the_page_follows_the_table(self, pages, ending, mode, title):
        rid = _run()
        assert await run_end.end(rid, ending, task=_task(mode)) is not None
        await _quiet()
        assert pages == ([title] if title else [])
        assert task_store.get_run(rid)["status"] == ending.status

    async def test_a_boot_that_does_not_catch_up_pages_only_its_later_runs(self, pages, monkeypatch):
        from services.infra import platform_marks
        monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot())
        monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())
        old, new = _run("run-before"), _run("run-after")
        platform_marks.note_boot_runs([old], catches_up=False)
        await run_end.end(old, run_end.failed("cut"), task=_task())
        await run_end.end(new, run_end.failed("cut"), task=_task())
        await _quiet()
        assert pages == ["Task failed: Count"]

    async def test_a_boot_that_catches_up_pages_its_runs(self, pages, monkeypatch):
        from datetime import datetime, timezone

        from services.infra import platform_marks
        monkeypatch.setattr(platform_marks, "_boot",
                            platform_marks.Boot(stamped=True, down_since=datetime.now(timezone.utc)))
        monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())
        old = _run("run-before")
        platform_marks.note_boot_runs([old], catches_up=True)
        await run_end.end(old, run_end.failed("cut"), task=_task())
        await _quiet()
        assert pages == ["Task failed: Count"]

    async def test_a_persons_stop_reads_stopped(self):
        rid = _run()
        await run_end.end(rid, run_end.stopped_by_person())
        row = task_store.get_run(rid)
        assert (row["status"], row["error_message"]) == (run_status.CANCELLED, "Interrupted by user")

    @pytest.mark.parametrize("won", [True, False])
    async def test_the_journal_says_how_the_run_ended(self, pages, caplog, won):
        """A run's turn a person stopped is logged as the status its end
        wrote, never as completed; an end another writer took first says so."""
        import logging

        from services.scheduler import task_run
        rid = _run()
        if not won:
            await run_end.end(rid, run_end.failed("cut"))
        run = task_run.TaskRun(rid, "s-log", _task("none"), "count", "manual", None, 1, None, None, "")
        run.final_status = run_status.USER_INTERRUPTED
        with caplog.at_level(logging.INFO, logger="otodock.scheduler"):
            await run._stamp_end()
        said = "status=cancelled," if won else "status=ended before,"
        assert f"Task ended: run={rid}, task=task-end, {said}" in caplog.text
        assert "Task completed" not in caplog.text

    async def test_a_queued_run_the_platform_ends_pages_by_its_task(self, pages):
        """An offboarding ends a run still queued: the frame's task pages its
        people as a failure (on ``auto``), as any platform failure does."""
        from services.scheduler import runner
        rid = _run("run-queued")
        shared._platform_interrupts[rid] = "Its person no longer has access to the agent."
        try:
            await runner._end_unstamped(rid, task=_task("auto"))
        finally:
            shared._platform_interrupts.pop(rid, None)
        await _quiet()
        assert task_store.get_run(rid)["status"] == run_status.FAILED
        assert pages == ["Task failed: Count"]

    async def test_the_winner_alone_sends_its_frame_its_page_and_its_report(self, pages):
        rid = _run()
        reports: list[int] = []
        q: asyncio.Queue = asyncio.Queue()
        shared._run_event_buffer[rid] = []
        shared._run_subscribers[rid] = [q]

        async def _report() -> None:
            reports.append(1)

        await run_end.end(rid, run_end.failed("boom"), task=_task(delegated=True), report=_report)
        assert await run_end.end(rid, run_end.finished(), task=_task(delegated=True),
                                 report=_report) is None
        await _quiet()
        assert q.get_nowait() == {"type": "done", "status": run_status.FAILED}
        assert q.empty() and rid not in shared._run_subscribers
        assert pages == ["Task failed: Count"] and reports == [1]

    async def test_a_second_end_pages_and_reports_nothing(self, pages):
        rid = _run()
        await run_end.end(rid, run_end.finished(completed_at="x"), task=_task())
        set_status(rid, run_status.RUNNING)
        reports: list[int] = []

        async def _report() -> None:
            reports.append(1)

        row = await run_end.end(rid, run_end.failed("reaped"), task=_task(), report=_report)
        await _quiet()
        assert row is not None and row["first_end"] is False
        assert pages == ["Task Complete: Count"] and reports == []

    async def test_the_page_goes_out_before_a_report_that_raises(self, pages):
        rid = _run()

        async def _report() -> None:
            raise RuntimeError("delivery")

        with pytest.raises(RuntimeError):
            await run_end.end(rid, run_end.failed("boom"), task=_task(delegated=True), report=_report)
        await _quiet()
        assert pages == ["Task failed: Count"]


def _verdict(chat_id: str, status: str) -> None:
    """A check's newest verdict on ``chat_id``: ``lint``, after two rounds."""
    from storage.checks import db_checks
    db_checks.insert_verdict(
        agent="agent-x", owner="", check_name="lint", section="script", status=status,
        passed=status == "pass", score=None, findings=[], summary="two tests fail", reason="",
        session_id="", chat_id=chat_id, run_id="", judge_run_id="", user_sub="", round_no=2,
        ran_on="local", engine="", model="", cost_usd=0, duration_ms=0, script_sha256="")


#: A check's report, as the run's row keeps it (``evaluator.final_failure``).
_CHECK_REPORT = "check lint did not pass after 2 rounds: two tests fail"


@pytest.mark.asyncio
class TestHowARunsTurnEnds:
    """One table for a live run's turn and a replayed one (``run_end.of_turn``;
    the replay's own tests are ``test_go_on.py``'s)."""

    @pytest.mark.parametrize("check", ["fail", "pass"])
    async def test_a_check_that_did_not_pass_fails_a_live_run_with_its_report(self, pages, check):
        from core.session import session_kind
        from services.scheduler import task_run
        rid = _run("run-checked")
        run = task_run.TaskRun(rid, "s-checked", _task("none"), "count", "manual", None, 1, None, None, "")
        _verdict(session_kind.task_chat_id(rid), check)
        run.final_status = run_status.COMPLETED
        await run._stamp_end()
        row = task_store.get_run(rid)
        if check == "pass":
            assert (run.final_status, row["status"]) == (run_status.COMPLETED, run_status.COMPLETED)
            return
        assert (run.final_status, row["status"], row["error_message"]) == (
            run_status.FAILED, run_status.FAILED, _CHECK_REPORT)

    async def test_the_first_that_holds_decides(self):
        """A typed ending before a limit notice, before an engine error, before
        a person's Stop; a ``stopped`` ending is a person's Stop; an ending's
        words are kept to the row's length."""
        from core.events import turn_ending
        long = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="x" * 3000)
        status, ending = await run_end.of_turn(
            "run-none", long, stopped=True, limit_line="out of usage", error="boom")
        assert (status, ending.who, len(ending.body)) == (run_status.FAILED, run_end.Who.FAILED, 2000)
        status, ending = await run_end.of_turn("run-none", None, stopped=True,
                                               limit_line="out of usage", error="boom")
        assert (status, ending.who, ending.stopped) == (run_status.FAILED, run_end.Who.ENGINE, "usage limit")
        status, ending = await run_end.of_turn("run-none", None, stopped=True, error="boom")
        assert (status, ending.body) == (run_status.FAILED, "boom")
        stop = turn_ending.TurnEnding(reason=turn_ending.STOPPED)
        status, ending = await run_end.of_turn("run-none", stop)
        assert (status, ending.who) == (run_status.USER_INTERRUPTED, run_end.Who.PERSON)


_WRITERS = {"create_run", "open_round", "stamp_running", "end_run", "end_many", "reopen_for_person_turn"}


_UPDATE_RUNS = re.compile(r"UPDATE\s+task_runs\b(?P<rest>.*)", re.IGNORECASE | re.DOTALL)
_STATUS_SET = re.compile(r"(?<![\w.])status\s*=", re.IGNORECASE)
_WHERE = re.compile(r"\bWHERE\b", re.IGNORECASE)


def _sets_status(sql: str) -> bool:
    """Whether an UPDATE of ``task_runs`` assigns ``status``: in its SET
    clause, before its WHERE, whatever lines it spans."""
    m = _UPDATE_RUNS.search(sql)
    if m is None:
        return False
    rest = m.group("rest")
    where = _WHERE.search(rest)
    return bool(_STATUS_SET.search(rest[:where.start()] if where else rest))


def _text_of(node: ast.AST) -> str | None:
    """The text a string expression holds: a literal (adjacent ones are one
    already), an f-string's literal parts, a ``+`` of such parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text_of(node.left), _text_of(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _statements(source: str) -> list[tuple[int, str]]:
    """Every string expression of a module that names an UPDATE of
    ``task_runs``, with its line."""
    found = []
    for node in ast.walk(ast.parse(source)):
        text = _text_of(node)
        if text is not None and _UPDATE_RUNS.search(text):
            found.append((getattr(node, "lineno", 0), text))
    return found


def test_the_scan_reads_a_statement_across_lines_and_pieces():
    split = ('conn.execute("""UPDATE task_runs\n               SET output_text = %s,\n'
             '                   status = %s\n             WHERE id = %s""", args)')
    pieces = 'conn.execute("UPDATE task_runs " "SET status=%s " "WHERE id=%s", args)'
    added = 'conn.execute("UPDATE task_runs " + f"SET {col}=%s, status=%s WHERE id=%s", args)'
    for source in (split, pieces, added):
        assert any(_sets_status(sql) for _, sql in _statements(source))
    assert not _sets_status("UPDATE task_runs SET session_id=%s\n WHERE status = %s AND id=%s")
    assert not _sets_status("UPDATE task_runs SET report_status=%s WHERE id=%s")
    assert not _sets_status("UPDATE chats SET status=%s WHERE id=%s")


def _production_files() -> list[pathlib.Path]:
    return [p for p in PROXY_DIR.rglob("*.py")
            if "tests" not in p.parts and "venv" not in p.parts]


def test_no_production_code_writes_a_runs_status_outside_the_stores_writers():
    """``update_run`` takes no status, and only the store's writers name the
    column in a statement."""
    found: list[str] = []
    for path in _production_files():
        text = path.read_text(encoding="utf-8")
        if "update_run" in text:
            for node in ast.walk(ast.parse(text)):
                if (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", ""))
                        == "update_run" and any(k.arg == "status" for k in node.keywords)):
                    found.append(f"{path.relative_to(PROXY_DIR)}:{node.lineno}")
        if "UPDATE task_runs" in text and path.name != "db_tasks.py":
            found.extend(f"{path.relative_to(PROXY_DIR)}:{line}: a statement on task_runs"
                         for line, sql in _statements(text) if _sets_status(sql))
    assert found == []
    source = (PROXY_DIR / "storage/automation/db_tasks.py").read_text(encoding="utf-8")
    writers = {f.name for f in ast.parse(source).body if isinstance(f, ast.FunctionDef)
               and any(_sets_status(sql) for _, sql in _statements(ast.get_source_segment(source, f) or ""))}
    assert writers and writers <= _WRITERS
