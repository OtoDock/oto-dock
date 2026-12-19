"""A press's job (services/tool_jobs/press.py, headless_exec.execute_app_tool):
a press from a host that follows jobs answers ``running`` past its wait, its
call goes on outside the pool to its tool's limit, its answer is kept for its
presser and its fee counted once; a press nobody follows keeps today's
answer. The real stdio fake tool of the press tests runs the calls."""

from __future__ import annotations

import asyncio

import pytest

from services.apps import headless_exec as hx
from services.tool_jobs import jobs, press
from storage.mcp import tool_job_store as store
from tests.apps.test_headless_exec import _reset, _shared_row, fake_mcp  # noqa: F401

NAP = {"id": "nap", "label": "Make the preview", "type": "mcp_tool", "mcp": "test-mcp", "tool": "nap"}


@pytest.fixture
def quick(temp_db, monkeypatch):
    monkeypatch.setattr(press, "PRESS_WAIT_S", 0.3)
    jobs._press_running.clear()
    press._reserved[0] = 0
    yield
    jobs._press_running.clear()


async def _until_ended(job_id: str) -> dict:
    for _ in range(200):
        row = store.get(job_id)
        if row and row["ended_at"]:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("the press's job did not end")


@pytest.mark.usefixtures("fake_mcp")
def test_a_press_past_its_wait_answers_running_to_a_host_that_follows(quick):
    async def main():
        out = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 1.5}, reach=hx.FULL,
                                        follow=True, presser="ana")
        assert out["status"] == "running" and out["job"]
        assert press.read(out["job"], "hx-app-1", "ana") == {"status": "running", "job": out["job"]}
        assert not hx._pool    # the entry left the pool
        await _until_ended(out["job"])
        assert press.read(out["job"], "hx-app-1", "ana") == {"status": "done", "result": "awake"}
        assert out["job"] not in jobs._press_running
        await hx.close_all()
    asyncio.run(main())


@pytest.mark.usefixtures("fake_mcp")
def test_a_press_without_a_follower_keeps_its_wait(quick):
    async def main():
        out = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 0.6}, reach=hx.FULL)
        assert out == {"status": "done", "result": "awake"}
        assert store.running() == []
        await hx.close_all()
    asyncio.run(main())


@pytest.mark.usefixtures("fake_mcp")
def test_a_tool_whose_limit_is_the_wait_keeps_todays_answer(quick, monkeypatch):
    from core.layers.direct.mcp import AgentMCPManager
    monkeypatch.setattr(AgentMCPManager, "call_limit_of", lambda self, name: press.PRESS_WAIT_S)

    async def main():
        out = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 0.6}, reach=hx.FULL,
                                        follow=True, presser="ana")
        assert out == {"status": "done", "result": "awake"} and store.running() == []
        await hx.close_all()
    asyncio.run(main())


@pytest.mark.usefixtures("fake_mcp")
def test_press_jobs_outside_the_pool_are_bounded(quick, monkeypatch):
    monkeypatch.setattr(press, "MAX_PRESS_JOBS", 0)

    async def main():
        out = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 0.6}, reach=hx.FULL,
                                        follow=True, presser="ana")
        assert out == {"status": "done", "result": "awake"} and store.running() == []
        await hx.close_all()
    asyncio.run(main())


@pytest.mark.usefixtures("fake_mcp")
def test_the_same_press_again_reads_its_running_job(quick):
    async def main():
        first = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 1.5}, reach=hx.FULL,
                                          follow=True, presser="ana")
        again = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 1.5}, reach=hx.FULL,
                                          follow=True, presser="ana")
        other = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 1.5}, reach=hx.FULL,
                                          follow=True, presser="maria")
        assert again == {"status": "running", "job": first["job"]}
        assert other == {"status": "error", "reason": "This action is already running"}
        await _until_ended(first["job"])
        await hx.close_all()
    asyncio.run(main())


@pytest.mark.usefixtures("fake_mcp")
def test_a_press_job_is_charged_once_when_it_answers(quick, monkeypatch):
    charged: list[str] = []

    async def _charge(name, args, answer, payer, session_id):
        charged.append(answer)
    monkeypatch.setattr(hx, "_charge", _charge)

    async def main():
        out = await hx.execute_app_tool(_shared_row(), NAP, {"seconds": 1.2}, reach=hx.FULL,
                                        follow=True, presser="ana", payer={"user_sub": "ana"})
        await _until_ended(out["job"])
        await hx.close_all()
    asyncio.run(main())
    assert charged == ["awake"]


def test_a_press_job_is_read_by_its_presser_alone(temp_db):
    job_id = press.open_job(_shared_row(), NAP, {}, presser="ana", flight="x", owner={})
    assert press.read(job_id, "hx-app-1", "maria") is None
    assert press.read(job_id, "another-app", "ana") is None
    assert press.read(job_id, "hx-app-1", "ana") == {"status": "running", "job": job_id}
    jobs._press_running.discard(job_id)


@pytest.mark.asyncio
async def test_a_press_job_ends_lost_at_the_boot_and_its_page_reads_why(temp_db, monkeypatch):
    from services.infra import platform_marks
    job_id = press.open_job(_shared_row(), NAP, {}, presser="ana", flight="x", owner={})
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot())
    await jobs.at_boot()
    assert press.read(job_id, "hx-app-1", "ana") == {"status": "error", "reason": press.RESTARTED}
    jobs._press_running.discard(job_id)


@pytest.mark.parametrize("follow,signed_in,actor,handler,want", [
    (True, True, "", "", True),
    (False, True, "", "", False),
    (True, True, "share:abc", "", False),     # a link's visitor keeps today's 60 s
    (True, False, "delivery:d1", "on_wake", False),
    (True, False, "", "", False),
])
def test_only_a_signed_in_persons_page_follows_a_press_job(follow, signed_in, actor, handler, want):
    from api.apps.app_actions import press_follows
    from auth.providers import UserContext
    u = UserContext(sub="ana", email="", name="Ana", role="member") if signed_in else None
    assert press_follows(follow, u, actor=actor, handler=handler) is want
