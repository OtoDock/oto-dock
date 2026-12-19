"""A judge's spend counts each judge chat's usage once.

A judge whose verdict asks again runs twice in one chat: the chat's usage is
one bill, not one per run. One reader serves the usage page's spend per
check and the daily cap (``db_usage.get_usage_by_check``,
``db_checks.judge_spend_today``).
"""

from __future__ import annotations

import pytest

from storage import database as task_store
from storage.billing import db_usage
from storage.checks import db_checks

pytestmark = pytest.mark.usefixtures("temp_db")

DAY = "2020-01-01T00:00:00+00:00"


def _check_run(run_id: str, chat_id: str, agent: str = "agent-j", check: str = "coding") -> None:
    task_store.create_run(run_id, "task-judge", agent, "manual", f"check:{check}", "judge",
                          task_type="check")
    task_store.update_run(run_id, chat_id=chat_id)


def test_a_chat_with_two_judge_runs_counts_its_usage_once():
    _check_run("run-j1", "check-chat-1")
    _check_run("run-j2", "check-chat-1")
    db_usage.insert_usage_record(None, "agent-j", "agent", "task", "check-chat-1", 0.10)
    assert db_checks.judge_spend_today("agent-j", DAY) == pytest.approx(0.10)


def test_two_judge_chats_add_up_and_another_agents_do_not():
    _check_run("run-j3", "check-chat-3")
    _check_run("run-j4", "check-chat-4")
    _check_run("run-x", "check-chat-x", agent="agent-other")
    for chat, cost in (("check-chat-3", 0.10), ("check-chat-4", 0.05), ("check-chat-x", 1.00)):
        db_usage.insert_usage_record(None, "agent-j", "agent", "task", chat, cost)
    assert db_checks.judge_spend_today("agent-j", DAY) == pytest.approx(0.15)


def test_the_usage_page_counts_a_judge_and_its_retry_in_one_chat_once():
    _check_run("run-j5", "check-chat-5")
    _check_run("run-j6", "check-chat-5")
    _check_run("run-j7", "check-chat-7", check="tone")
    db_usage.insert_usage_record(None, "agent-j", "agent", "task", "check-chat-5", 0.10)
    db_usage.insert_usage_record(None, "agent-j", "agent", "task", "check-chat-5", 0.02)
    db_usage.insert_usage_record(None, "agent-j", "agent", "task", "check-chat-7", 0.05)
    rows = db_usage.get_usage_by_check(DAY, "2999-01-01T00:00:00+00:00")
    assert [(r["check_name"], round(r["total_cost"], 4), r["run_count"]) for r in rows] == [
        ("coding", 0.12, 2), ("tone", 0.05, 1)]
    assert db_checks.judge_spend_today("agent-j", DAY) == pytest.approx(0.17)
