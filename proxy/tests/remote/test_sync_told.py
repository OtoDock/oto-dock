"""What the sync tells of a copy it kept in the Recover bin (``core/remote/sync/told.py``):
the notice is written with the copy on its own row, told once its change has ended, and a
cancel, an error, a lost answer or a restart between the copy and the notice loses nothing."""

import asyncio
import time

import pytest

from core.remote import remote_workspace_apply
from core.remote.sync import keep, push, told
from storage.files import file_author_store, recover_bin_store
from storage.files.schema import init_recover_bin_based, init_recover_bin_notice
from storage.pg import get_conn
from tests.remote.sync_rig import AGENT, MACHINE, REL, forget_what_a_restart_forgets

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"


def _people(monkeypatch) -> None:
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")


def _targets(world) -> list[str]:
    return [n["target"] for n in world.notices]


def _no_teller_runs() -> None:
    """The teller a door's end started is stopped: only the sweep's round tells."""
    for teller in told._tellers.values():
        teller.cancel()


async def _clash(world, monkeypatch, *, platform_newer: bool):
    """Alice's save in OtoDock and Bob's change on his own computer, both since the
    copy the two last held. The newer stands: the other is the loser."""
    _people(monkeypatch)
    m = await world.machine()
    world.in_step(m, REL, V1, author="alice")
    world.write(REL, V2, age=0 if platform_newer else 600)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=600 if platform_newer else 0)
    return m


async def test_a_copy_a_merge_keeps_is_told_once_the_merge_ends(sync_world, monkeypatch):
    m = await _clash(sync_world, monkeypatch, platform_newer=False)
    await sync_world.merge(m, username="bob")
    await sync_world.told()
    assert sync_world.binned() == [(REL, "conflict", V2)] and _targets(sync_world) == ["sub-alice"]
    assert not recover_bin_store.owed(AGENT)


async def test_a_copy_kept_by_a_merge_cancelled_before_its_notices_is_told(sync_world, monkeypatch):
    m = await _clash(sync_world, monkeypatch, platform_newer=False)

    async def cut(self, run):
        raise asyncio.CancelledError

    monkeypatch.setattr(remote_workspace_apply.RemoteWorkspaceApplyMixin, "_apply_scrubs", cut)
    monkeypatch.setattr(told, "TELL_SOON_S", 3600.0)
    with pytest.raises(asyncio.CancelledError):
        await sync_world.merge(m, username="bob")
    _no_teller_runs()
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert not sync_world.notices and len(recover_bin_store.owed(AGENT)) == 1
    await push.sweep(sync_world.cm)
    assert _targets(sync_world) == ["sub-alice"] and not recover_bin_store.owed(AGENT)


async def test_a_copy_kept_by_a_push_cancelled_as_it_starts_is_told(sync_world, monkeypatch):
    """The push is cancelled as it starts: the door counts the computer's copy as
    replaced, so it stands in the bin and Bob is told of it."""
    m = await _clash(sync_world, monkeypatch, platform_newer=True)

    async def cut(*a, **kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(push, "push_platform_copy", cut)
    monkeypatch.setattr(told, "TELL_SOON_S", 3600.0)
    with pytest.raises(asyncio.CancelledError):
        await sync_world.merge(m, username="bob")
    _no_teller_runs()
    assert sync_world.binned() == [(REL, "conflict", V3)] and not sync_world.notices
    await push.sweep(sync_world.cm)
    assert _targets(sync_world) == ["sub-bob"]


async def test_a_copy_kept_by_a_push_cut_right_after_a_frame_went_is_told(sync_world, monkeypatch):
    """The push's first frame is out, so the computer's copy may be replaced: it
    stands in the bin, and Bob is told of it."""
    m = await _clash(sync_world, monkeypatch, platform_newer=True)
    conn = sync_world.cm.get_connection(MACHINE)
    real = conn.enqueue_send
    went: list[dict] = []

    async def cut(msg, **kw):
        await real(msg, **kw)
        if msg.get("type") == "file_push":
            went.append(msg)
            raise asyncio.CancelledError

    monkeypatch.setattr(conn, "enqueue_send", cut)
    monkeypatch.setattr(told, "TELL_SOON_S", 3600.0)
    with pytest.raises(asyncio.CancelledError):
        await sync_world.merge(m, username="bob")
    _no_teller_runs()
    assert went and sync_world.binned() == [(REL, "conflict", V3)] and not sync_world.notices
    await push.sweep(sync_world.cm)
    assert _targets(sync_world) == ["sub-bob"]


async def test_an_owed_notice_outlives_a_restart(sync_world, monkeypatch):
    m = await _clash(sync_world, monkeypatch, platform_newer=False)

    async def cut(self, run):
        raise asyncio.CancelledError

    monkeypatch.setattr(remote_workspace_apply.RemoteWorkspaceApplyMixin, "_apply_scrubs", cut)
    monkeypatch.setattr(told, "TELL_SOON_S", 3600.0)
    with pytest.raises(asyncio.CancelledError):
        await sync_world.merge(m, username="bob")
    _no_teller_runs()
    forget_what_a_restart_forgets()
    assert not sync_world.notices
    await push.sweep(sync_world.cm)
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_copy_still_held_for_its_change_is_not_told_yet(sync_world, monkeypatch):
    _people(monkeypatch)
    sync_world.write(REL, V2)
    async with keep.Held() as held:
        copy = await keep.keep_platform_copy(AGENT, REL, "conflict", held=held,
                                             notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
        assert copy.entry is not None
        await told.tell_owed(AGENT)
        assert not sync_world.notices
        held.gone()
    await sync_world.told()
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_copy_taken_back_owes_nothing(sync_world, monkeypatch):
    _people(monkeypatch)
    sync_world.write(REL, V2)
    async with keep.Held() as held:
        await keep.keep_platform_copy(AGENT, REL, "conflict", held=held,
                                      notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await told.tell_owed(AGENT)
    await sync_world.told()
    assert not sync_world.binned() and not sync_world.notices


@pytest.mark.parametrize("told_before", [False, True], ids=["kept with no notice", "told already"])
async def test_an_entry_a_later_copy_rests_on_takes_its_notice(sync_world, monkeypatch, told_before):
    """The same bytes of the path in the bin already: the copy rests on that entry,
    which takes the notice when it owed none, and is told once either way."""
    _people(monkeypatch)
    entry = recover_bin_store.capture(AGENT, REL, V2, "conflict",
                                      notice=told.notice(told.REPLACED, "platform", "alice", MACHINE)
                                      if told_before else None)
    if told_before:
        await told.tell_owed(AGENT)
    copy = await keep.keep_bytes(AGENT, REL, V2, "conflict",
                                 notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await sync_world.told()
    await told.tell_owed(AGENT)
    assert copy.kept is keep.Kept.ALREADY and entry is not None
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_computers_copy_already_in_the_bin_gives_that_entry_its_notice(sync_world, monkeypatch):
    """The computer's losing copy is in the bin already, on a row that owes nothing
    (kept before notices): it is not pulled again, and that row takes its notice."""
    m = await _clash(sync_world, monkeypatch, platform_newer=True)
    assert recover_bin_store.capture(AGENT, REL, V3, "conflict") is not None
    await sync_world.merge(m, username="bob")
    await sync_world.told()
    assert sync_world.binned() == [(REL, "conflict", V3)] and _targets(sync_world) == ["sub-bob"]


async def test_a_large_deletes_copy_already_in_the_bin_gives_that_entry_its_notice(sync_world, monkeypatch):
    """A delete's copy too large for the room a delete may take, its bytes in the
    bin already on a row that owes nothing: that row takes the notice."""
    _people(monkeypatch)
    data = b"x" * (keep.SMALL_BYTES + 1)
    sync_world.write(REL, data)
    assert recover_bin_store.capture(AGENT, REL, data, "deleted") is not None
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 2 * len(data))
    copy = await keep.keep_platform_copy(AGENT, REL, "deleted", room=keep.Room.DELETE,
                                         notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await told.tell_owed(AGENT)
    assert copy.kept is keep.Kept.ALREADY and _targets(sync_world) == ["sub-alice"]


async def test_a_notice_names_only_copies_that_stand(sync_world, monkeypatch):
    _people(monkeypatch)
    gone = recover_bin_store.capture(AGENT, REL, V2, "conflict",
                                     notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    recover_bin_store.capture(AGENT, "workspace/other.md", V3, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    recover_bin_store.delete(gone["entry_id"])
    await told.tell_owed(AGENT)
    assert len(sync_world.notices) == 1 and "other.md" in sync_world.notices[0]["body"]
    assert "notes.md" not in sync_world.notices[0]["body"]


async def test_an_owed_notice_is_told_once(sync_world, monkeypatch):
    _people(monkeypatch)
    recover_bin_store.capture(AGENT, REL, V2, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await asyncio.gather(told.tell_owed(AGENT), told.tell_owed())
    await told.tell_owed(AGENT)
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_merging_pairs_copies_are_told_at_its_end(sync_world, monkeypatch):
    _people(monkeypatch)
    recover_bin_store.capture(AGENT, REL, V2, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    async with sync_world.cm.get_sync_lock(MACHINE, AGENT):
        await push.sweep(sync_world.cm)
        assert not sync_world.notices
    await told.tell_owed(AGENT)
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_notice_that_did_not_go_out_stays_owed(sync_world, monkeypatch):
    from services.notifications import notification_manager
    _people(monkeypatch)
    recover_bin_store.capture(AGENT, REL, V2, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    sent = notification_manager.fire_notification

    async def refuse(**kw):
        raise RuntimeError("the notices are down")

    monkeypatch.setattr(notification_manager, "fire_notification", refuse)
    await told.tell_owed(AGENT)
    assert len(recover_bin_store.owed(AGENT)) == 1
    monkeypatch.setattr(notification_manager, "fire_notification", sent)
    await told.tell_owed(AGENT)
    assert _targets(sync_world) == ["sub-alice"] and not recover_bin_store.owed(AGENT)


async def test_one_report_of_three_files_that_lose_is_one_notice(sync_world, monkeypatch):
    """A burst of live writes is told once: the teller waits for the last copy of
    the burst, and the write sends nothing itself."""
    _people(monkeypatch)
    monkeypatch.setattr(told, "TELL_SOON_S", 2.0)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    names = [f"workspace/b{n}.md" for n in range(3)]
    for rel in names:
        sync_world.in_step(m, rel, V1)
    m.begin("s-1")
    for rel in names:
        sync_world.write(rel, V2, age=60)
        file_author_store.record(AGENT, rel, "alice")
        m.put(rel, V3, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.told()
    assert sorted(entry for entry, _reason, _data in sync_world.binned()) == names
    assert len(sync_world.notices) == 1 and _targets(sync_world) == ["sub-alice"]
    assert sync_world.notices[0]["body"].endswith(": b0.md, b1.md and b2.md.")


async def test_the_sweep_tells_what_is_owed_whatever_its_other_steps_did(sync_world, monkeypatch):
    _people(monkeypatch)
    await sync_world.machine()
    assert recover_bin_store.capture(AGENT, REL, V2, "conflict", notice=told.notice(
        told.REPLACED, "platform", "alice", MACHINE)) is not None

    async def broken(*a, **kw):
        raise RuntimeError("another step of the round")

    monkeypatch.setattr(push, "_tell", broken)
    await push.sweep(sync_world.cm)
    assert _targets(sync_world) == ["sub-alice"]


async def test_a_copy_whose_person_maps_to_nobody_is_told_to_the_managers(sync_world, monkeypatch):
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: None)
    recover_bin_store.capture(AGENT, REL, V2, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await told.tell_owed(AGENT)
    assert [(n["scope"], n["target"]) for n in sync_world.notices] == [("agent", AGENT)]
    assert not recover_bin_store.owed(AGENT)


async def test_a_row_from_before_notices_owes_nothing(sync_world):
    """A database from 2.0 has neither the notice column nor the mark of a base row:
    the migrations add them in their order, its rows owe nothing and count as no
    base row, and they run again with no change."""
    with get_conn() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_recover_bin_owed")
        conn.execute("ALTER TABLE recover_bin DROP COLUMN based")
        conn.execute("ALTER TABLE recover_bin DROP COLUMN notice")
        conn.execute(
            "INSERT INTO recover_bin (entry_id, agent_slug, rel_path, original_name, reason, scope, owner_sub, "
            "binned_at, file_hash, size, expires_at) VALUES ('e-20', %s, %s, 'notes.md', 'conflict', 'shared', '', "
            "'2026-11-01T00:00:00+00:00', 'sha256:x', 3, '2999-01-01T00:00:00+00:00')", (AGENT, REL))
        for _ in range(2):
            init_recover_bin_notice(conn)
            init_recover_bin_based(conn)
        row = conn.execute("SELECT notice, based FROM recover_bin WHERE entry_id='e-20'").fetchone()
    assert row["notice"] is None and row["based"] is None and recover_bin_store.owed(AGENT) == []


# -- who hears ---------------------------------------------------------------------------------


def _members(monkeypatch, **roles_by_name) -> None:
    """The agent's users, by name, with their role there."""
    monkeypatch.setattr(told, "_members", lambda agent: {f"sub-{n}": r for n, r in roles_by_name.items()})


def _owed(rel: str, person: str, data: bytes = V2) -> None:
    recover_bin_store.capture(AGENT, rel, data, "conflict",
                              notice=told.notice(told.REPLACED, "satellite", person, MACHINE))


def _heard(world) -> list[tuple]:
    return sorted((n["scope"], n["target"], n.get("audience"), n["body"]) for n in world.notices)


async def test_a_persons_folder_is_told_to_its_owner_alone(sync_world, monkeypatch):
    """Whoever wrote the copy, a copy kept as Alice's is hers: never the managers',
    never an admin's."""
    _people(monkeypatch)
    _members(monkeypatch, alice="viewer", bob="manager", root="admin")
    _owed("users/alice/notes.md", "bob")
    await told.tell_owed(AGENT)
    assert [(n["scope"], n["target"]) for n in sync_world.notices] == [("user", "sub-alice")]


async def test_a_person_who_left_the_agent_hears_nothing_of_their_folder(sync_world, monkeypatch):
    """Her account stands, she is no user of the agent: nobody is told, the
    managers neither, and the row is not asked again."""
    _people(monkeypatch)
    _members(monkeypatch, bob="manager")
    _owed("users/alice/notes.md", "alice")
    await told.tell_owed(AGENT)
    assert not sync_world.notices and not recover_bin_store.owed(AGENT)


async def test_a_folder_whose_name_maps_to_nobody_is_told_to_the_managers(sync_world, monkeypatch):
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: None if name == "zed" else f"sub-{name}")
    _members(monkeypatch, bob="manager")
    _owed("users/zed/notes.md", "")
    await told.tell_owed(AGENT)
    assert [(n["scope"], n["target"], n["audience"]) for n in sync_world.notices] == [("agent", AGENT, "manager")]


@pytest.mark.parametrize(("rel", "role", "by_name"), [
    ("knowledge/notes.md", "contributor", False), ("knowledge/notes.md", "manager", True),
    ("workspace/notes.md", "contributor", True), ("workspace/notes.md", "viewer", False),
    ("config/notes.md", "editor", False)])
async def test_a_named_person_who_may_not_recover_a_copy_is_not_told_by_name(sync_world, monkeypatch, rel, role,
                                                                             by_name):
    """The person named is told when the Recover bin lets them recover the copy,
    else the managers are."""
    _people(monkeypatch)
    _members(monkeypatch, bob=role)
    _owed(rel, "bob")
    await told.tell_owed(AGENT)
    assert [n["target"] for n in sync_world.notices] == (["sub-bob"] if by_name else [AGENT])


async def test_one_notice_never_mixes_a_shared_and_a_personal_file(sync_world, monkeypatch):
    _people(monkeypatch)
    _members(monkeypatch, alice="viewer")
    _owed("workspace/plan.md", "")
    _owed("users/alice/diary.md", "", V3)
    await told.tell_owed(AGENT)
    managers = [n for n in sync_world.notices if n["scope"] == "agent"]
    hers = [n for n in sync_world.notices if n["scope"] == "user"]
    assert len(managers) == len(hers) == 1
    assert "plan.md" in managers[0]["body"] and "diary.md" not in managers[0]["body"]
    assert "diary.md" in hers[0]["body"] and hers[0]["target"] == "sub-alice"


async def test_a_not_on_a_computer_notice_names_a_persons_file_to_them_alone(sync_world, monkeypatch):
    """The sweep's notice of saves not on a computer yet goes by the same rule."""
    from core.remote import remote_file_cache
    _people(monkeypatch)
    _members(monkeypatch, alice="viewer")
    await sync_world.machine()
    for rel in ("workspace/plan.md", "users/alice/diary.md"):
        sync_world.write(rel, V2)
        entry = remote_file_cache.leave(MACHINE, AGENT, rel, remote_file_cache.REFUSED)
        entry.made -= told.TELL_AFTER_S
    await told._tell(sync_world.cm, {MACHINE}, time.monotonic())
    assert [(n["scope"], "diary.md" in n["body"]) for n in sorted(sync_world.notices, key=lambda n: n["scope"])] == [
        ("agent", False), ("user", True)]


async def test_a_send_that_failed_for_one_audience_is_sent_again_to_it_alone(sync_world, monkeypatch):
    from core.remote import remote_file_cache
    from services.notifications import notification_manager
    _people(monkeypatch)
    _members(monkeypatch, alice="viewer")
    await sync_world.machine()
    for rel in ("workspace/plan.md", "users/alice/diary.md"):
        sync_world.write(rel, V2)
        entry = remote_file_cache.leave(MACHINE, AGENT, rel, remote_file_cache.REFUSED)
        entry.made -= told.TELL_AFTER_S
    real, failed = notification_manager.fire_notification, []

    async def once(**kw):
        if kw["scope"] == "user" and not failed:
            failed.append(kw)
            raise RuntimeError("the send failed")
        return await real(**kw)

    monkeypatch.setattr(notification_manager, "fire_notification", once)
    await told._tell(sync_world.cm, {MACHINE}, time.monotonic())
    await told._tell(sync_world.cm, {MACHINE}, time.monotonic())
    await told._tell(sync_world.cm, {MACHINE}, time.monotonic())
    assert failed and sorted(n["scope"] for n in sync_world.notices) == ["agent", "user"]


async def test_the_words_follow_the_side_that_was_kept(sync_world, monkeypatch):
    _people(monkeypatch)
    recover_bin_store.capture(AGENT, REL, V2, "conflict",
                              notice=told.notice(told.REPLACED, "platform", "alice", MACHINE))
    await told.tell_owed(AGENT)
    assert sync_world.notices[0]["title"] == "Recover a file"
    assert "in OtoDock differed from the one on" in sync_world.notices[0]["body"]


def _senders() -> list[str]:
    from pathlib import Path
    root = Path(told.__file__).resolve().parents[1]
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                  if "fire_notification(" in p.read_text(encoding="utf-8"))


async def test_the_sync_sends_from_one_place():
    """Every notice of the sync goes out from ``told``. The two that tell of no
    file: a build tree that floods a sync, and a machine that went offline."""
    assert await asyncio.to_thread(_senders) == ["satellite_connection.py", "sync/told.py", "sync_delta_alerts.py"]


async def test_a_persons_unsaved_changes_are_told_to_them_alone(sync_world, monkeypatch):
    """Changes the document editor could not save, kept under a person's own
    folder, are told to that person in their own words."""
    _people(monkeypatch)
    rel = "users/bob/workspace/Not saved/offer.docx"
    copy = await keep.keep_bytes(AGENT, rel, b"bob's changes", "conflict",
                                 notice=told.notice(told.NOT_SAVED, "platform", "bob", ""), room=keep.Room.EVICT)
    assert copy.kept is keep.Kept.KEPT
    await sync_world.told()
    assert _targets(sync_world) == ["sub-bob"]
    assert (sync_world.notices[0]["title"], sync_world.notices[0]["body"]) == (
        "Recover your changes",
        "Your changes to “offer.docx” could not be saved, so they are kept in the Recover bin.")
