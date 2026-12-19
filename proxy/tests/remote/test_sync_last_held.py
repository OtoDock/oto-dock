"""The copy a machine and the platform last held, and when it ends.

A push's ack can come before its base row is written, so the hash the push carried
stands before the row until the row says what the machine holds. Each test here
moves what the machine holds by another door, and asks the live doors after it.
"""

import asyncio
import os

import pytest

from core.remote import machine_push_lane, remote_file_flow
from core.remote.sync import landing
from storage.files import file_author_store, sync_state_store
from tests.remote.sync_rig import AGENT, MACHINE, REL, settle, sha, until

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"


async def _pushed(world, data=V2):
    """A save of ``data`` reached the machine, where a session of alice's is open."""
    m = await world.machine()
    world.hold("s-1")
    world.in_step(m, REL, V1)
    world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    await world.save(REL, data)
    await world.quiet()
    assert m.holds(REL) == data and world.base(REL) == sha(data)
    m.begin("s-1")
    return m


async def _both_come_to(world, m, data, *, by):
    """Both sides hold ``data`` with nothing landed: a report of what the platform
    holds already, or a merge that finds both equal."""
    world.write(REL, data)
    m.put(REL, data, age=0)
    if by == "a report":
        await m.scan("s-1")
    else:
        await world.merge(m)
        m.begin("s-1")
    await world.quiet()
    assert world.base(REL) == sha(data)
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(data)


BY = pytest.mark.parametrize("by", ["a report", "a merge"])


async def test_the_row_takes_over_from_the_push(sync_world):
    await _pushed(sync_world)
    assert landing._landed[(MACHINE, AGENT, REL)][1] == ""
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V2)


@pytest.mark.parametrize("age", [0, 600], ids=["a new time", "an old time kept"])
@pytest.mark.parametrize("by", ["the lane", "a merge"])
async def test_the_same_bytes_made_again_after_a_delete_come_here(sync_world, by, age):
    """They are no echo of the copy that went, and the next merge takes them from nobody."""
    m = await _pushed(sync_world)
    if by == "the lane":
        await sync_world.delete(REL)
        await sync_world.quiet()
    else:
        await m.drop()
        await sync_world.delete(REL)
        machine_push_lane.reset()
        await m.connect()
        await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)
    assert sync_world.base(REL) is None and await landing.last_held(MACHINE, AGENT, REL) is None
    m.begin("s-1")
    m.put(REL, V2, age=age)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2


async def test_the_same_bytes_made_again_after_a_delete_reported_twice_come_here(sync_world):
    """The machine reports a delete that was recorded already: it holds nothing either."""
    m = await _pushed(sync_world)
    landing.note_push_landed(MACHINE, AGENT, REL, landing.receipt(), sha(V2))    # its row is not written yet
    await sync_world.delete(REL)
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    assert await landing.last_held(MACHINE, AGENT, REL) is None
    m.put(REL, V2, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2


@BY
async def test_a_delete_of_what_both_were_found_to_hold_is_applied(sync_world, by):
    m = await _pushed(sync_world)
    await _both_come_to(sync_world, m, V3, by=by)
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and m.holds(REL) is None
    assert sync_world.tombstone(REL)["origin"] == "live-delete"


@BY
async def test_an_edit_of_what_both_were_found_to_hold_is_no_clash(sync_world, monkeypatch, by):
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _pushed(sync_world)
    await _both_come_to(sync_world, m, V3, by=by)
    file_author_store.record(AGENT, REL, "bob")
    m.put(REL, b"a fourth", age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == b"a fourth" and not sync_world.binned() and not sync_world.notices


@BY
async def test_the_older_text_put_back_after_both_were_found_equal_lands(sync_world, by):
    m = await _pushed(sync_world)
    await _both_come_to(sync_world, m, V3, by=by)
    m.put(REL, V2, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2


# -- a push whose base row is late -----------------------------------------------------------


async def _row_held(world, monkeypatch, m):
    """A save's push was acked and its base row waits for the event."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    real_push = landing.record_pushed

    async def pushed(*a):
        reached.set()
        await go_on.wait()
        return await real_push(*a)

    monkeypatch.setattr(landing, "record_pushed", pushed)
    await world.save(REL, V2)
    await asyncio.wait_for(reached.wait(), 20)
    assert m.holds(REL) == V2
    return go_on


@pytest.mark.parametrize("what", ["a delete", "an edit", "both equal", "the platform's delete"])
async def test_a_late_row_of_a_push_takes_nothing_back(sync_world, monkeypatch, what):
    """What came in after the ack has the row: the push writes none over it. A
    report of the path waits for the push's row, written under the pair's lock."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    go_on = await _row_held(sync_world, monkeypatch, m)
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V2)
    m.begin("s-1")
    if what == "a delete":
        m.remove(REL)
    elif what == "the platform's delete":
        sync_world.path(REL).unlink()
        await landing.clear_base(MACHINE, AGENT, REL)
        m.remove(REL)
    else:
        if what == "both equal":
            sync_world.write(REL, V3)
        m.put(REL, V3, age=0)
    if what != "the platform's delete":
        await m.scan("s-1")
        if what == "both equal":
            await until(lambda: sync_world.base(REL) == sha(V3))
        else:
            await settle()
            assert sync_world.holds(REL) == V2
    go_on.set()
    await sync_world.quiet()
    assert sync_world.base(REL) == (None if "delete" in what else sha(V3))
    assert await landing.last_held(MACHINE, AGENT, REL) == sync_world.base(REL)
    assert what != "a delete" or sync_world.holds(REL) is None


async def test_a_merge_that_saw_the_machine_before_a_push_records_nothing_over_it(sync_world, monkeypatch):
    """The manifest lists both equal at V1, a save's push lands, then the noop runs."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    # V1's push there got no answer: the merge has no base to heal from, and a
    # save expects V1 there.
    sync_state_store.clear_one(MACHINE, AGENT, REL)
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, sha(V1))
    real = sync_world.layer._sync_apply

    async def saved_first(run):
        await sync_world.save(REL, V2)
        await sync_world.quiet()
        assert sync_world.base(REL) == sha(V2)
        return await real(run)

    monkeypatch.setattr(sync_world.layer, "_sync_apply", saved_first)
    await sync_world.merge(m)
    assert sync_world.base(REL) == sha(V2) and m.holds(REL) == V2


async def test_a_push_acked_while_the_machine_lists_its_tree_wins_over_the_noop(sync_world, monkeypatch):
    """The merge's place is taken before the machine is asked for its list: a save's
    push acked between that request and the plan is newer than what the list says,
    though the save has the size and time of the copy the plan saw."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    # V1's push there got no answer: the merge has no base to heal from, and a
    # save expects V1 there.
    sync_state_store.clear_one(MACHINE, AGENT, REL)
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, sha(V1))
    real = sync_world.cm.send_command
    twin = b"the first versioN"
    assert len(twin) == len(V1)

    async def saved_meanwhile(machine_id, msg, **kw):
        reply = await real(machine_id, msg, **kw)
        if msg.get("type") == "request_manifest":
            st = os.stat(sync_world.path(REL))
            await sync_world.save(REL, twin)
            os.utime(sync_world.path(REL), ns=(st.st_atime_ns, st.st_mtime_ns))
            await until(lambda: sync_world.base(REL) == sha(twin))
        return reply

    monkeypatch.setattr(sync_world.cm, "send_command", saved_meanwhile)
    await sync_world.merge(m)
    monkeypatch.setattr(sync_world.cm, "send_command", real)
    assert sync_world.base(REL) == sha(twin) and m.holds(REL) == twin


async def test_a_report_seen_before_a_push_proves_nothing_of_it(sync_world):
    await _pushed(sync_world)
    seen_at = landing.receipt()
    landing.note_push_landed(MACHINE, AGENT, REL, landing.receipt(), sha(V3))
    assert await landing.record_base(MACHINE, AGENT, REL, sha(V1), 1.0, seen_at=seen_at) is False
    assert sync_world.base(REL) == sha(V2) and await landing.last_held(MACHINE, AGENT, REL) == sha(V3)
    assert await landing.record_base(MACHINE, AGENT, REL, sha(V1), 1.0, seen_at=landing.receipt()) is True
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V1)


async def test_a_pushs_row_that_comes_while_the_equal_row_is_written_takes_nothing_back(sync_world, monkeypatch):
    """Both sides were found to hold the newer copy after a push's ack: the push's
    own row, whose turn comes while that row is on its way, writes nothing."""
    key = (MACHINE, AGENT, REL)
    sync_world.write(REL, V3)
    landing.note_push_landed(*key, landing.receipt(), sha(V2))
    seen = landing.receipt()
    real = landing.run_db

    async def the_pushs_turn(fn, *a, **kw):
        out = await real(fn, *a, **kw)
        if fn is sync_state_store.record_one and a[3] == sha(V3):
            await landing.record_pushed(*key, sha(V2), 1.0)
        return out

    monkeypatch.setattr(landing, "run_db", the_pushs_turn)
    assert await landing.record_base(*key, sha(V3), 1.0, seen_at=seen)
    monkeypatch.setattr(landing, "run_db", real)
    assert sync_world.base(REL) == sha(V3) and await landing.last_held(*key) == sha(V3)


async def test_a_noop_planned_before_a_machines_report_leaves_the_reports_base(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_state_store.clear_one(MACHINE, AGENT, REL)        # so the merge has a base to heal
    real = sync_world.cm.send_command

    async def edited_meanwhile(machine_id, msg, **kw):
        reply = await real(machine_id, msg, **kw)
        if msg.get("type") == "request_manifest":
            m.begin("s-1")
            m.put(REL, V2, age=0)
            await m.scan("s-1")
            await until(lambda: sync_world.base(REL) == sha(V2))
        return reply

    monkeypatch.setattr(sync_world.cm, "send_command", edited_meanwhile)
    await sync_world.merge(m)
    monkeypatch.setattr(sync_world.cm, "send_command", real)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)

