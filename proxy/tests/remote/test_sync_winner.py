"""Whose bytes win and whether the loser is kept (``core/remote/sync/winner.py``): the
rules alone. What each door does with an answer is in the doors' own files."""

import pytest

from core.remote.sync import winner


@pytest.mark.parametrize(("platform", "machine", "offset", "wins"), [
    (100.0, 102.0, 0.0, True), (100.0, 102.1, 0.0, False), (100.0, 90.0, 0.0, True),
    (100.0, 100.0, 5.0, False), (100.0, 110.0, -9.0, True), (100.0, 10_000.0, None, True)])
def test_the_newer_copy_wins_past_the_margin_and_the_platform_otherwise(platform, machine, offset, wins):
    assert winner.platform_wins(platform, machine, offset) is wins


@pytest.mark.parametrize(("machine", "offset", "outlives"), [
    (102.1, 0.0, True), (100.0, 5.0, True), (102.0, 0.0, False), (100.0, 0.0, False), (90.0, 0.0, False),
    (10_000.0, None, False)])
@pytest.mark.parametrize("machine_hash", ["h1", None], ids=["the copy the platform had", "not read"])
def test_a_copy_of_the_platforms_outlives_a_delete_the_clocks_put_before_it(
        machine, offset, outlives, machine_hash):
    assert winner.outlives_delete(machine_hash, "h1", machine, 100.0, offset) is outlives


@pytest.mark.parametrize(("machine", "offset", "outlives"), [
    (102.1, 0.0, True), (102.0, 0.0, True), (100.0, 0.0, True), (98.0, 0.0, True), (97.9, 0.0, False),
    (100.0, None, False), (95.0, 5.0, True)])
@pytest.mark.parametrize("base", ["h1", None], ids=["changed since", "never held"])
def test_a_copy_the_platform_never_had_is_not_risked_for_a_tie(machine, offset, outlives, base):
    assert winner.outlives_delete("h2", base, machine, 100.0, offset) is outlives


@pytest.mark.parametrize(("machine", "offset"), [(10_000.0, 0.0), (100.0, 0.0), (10_000.0, None)])
def test_the_bytes_of_a_push_that_got_no_answer_never_outlive_a_delete(machine, offset):
    """They are the platform's own, whatever their clock says."""
    assert winner.outlives_delete("h2", "h1", machine, 100.0, offset, unlanded=("h2",)) is False
    assert winner.outlives_delete("h2", "h1", 100.0, 100.0, 0.0, unlanded=("h3",)) is True


@pytest.mark.parametrize(("machine", "base", "unlanded", "ours"), [
    ("h1", "h1", (), True), ("h2", "h1", ("h2",), True), ("h2", None, ("h3", "h2"), True),
    ("h2", "h1", ("h3",), False), (None, None, (), False), ("", "", ("",), False), ("h2", None, (), False)])
def test_the_machine_holds_the_platforms_own_copy(machine, base, unlanded, ours):
    """The copy the two last held, or the bytes of a push that got no answer."""
    assert winner.machine_holds_ours(machine, base, unlanded) is ours


@pytest.mark.parametrize(("removed", "outlives"), [(100.0, True), (99.0, False), (None, False)])
@pytest.mark.parametrize("offset", [0.0, None])
def test_a_file_on_the_machine_that_made_this_very_delete_is_a_new_one(removed, outlives, offset):
    assert winner.outlives_delete("h1", "h1", 50.0, 100.0, offset, removed_there=removed) is outlives


@pytest.mark.parametrize("personal", [False, True], ids=["a shared folder", "a person's folder"])
@pytest.mark.parametrize("missed", ["", winner.REFUSED], ids=["no mark", "a refused save"])
@pytest.mark.parametrize("based", [True, False], ids=["a common copy known", "none known"])
@pytest.mark.parametrize("platform_won", [True, False], ids=["the platform's wins", "the machine's wins"])
@pytest.mark.parametrize(("author", "writer"), [
    ("alice", "bob"), ("alice", "alice"), (None, "bob"), ("alice", ""), (None, ""), ("", "")])
def test_the_loser_is_always_kept_and_named_for_its_own_writer(author, writer, platform_won, based, missed,
                                                                personal):
    """Whoever wrote either copy, and in whatever folder: the copy that loses is
    kept and named for its own writer."""
    keep = winner.loser_to_keep(author, writer, platform_won, based=based, personal=personal, missed_save=missed)
    assert (keep.side, keep.reason, keep.notify) == (
        "satellite" if platform_won else "platform", "conflict", (writer if platform_won else author) or None)


@pytest.mark.parametrize(("author", "writer", "personal", "missed", "based", "free_only"), [
    ("alice", "alice", False, "", False, True),
    (None, "alice", True, "", False, True),
    ("alice", "bob", True, "", False, True),
    ("alice", "alice", False, "", True, False),
    (None, "alice", True, "", True, False),
    ("alice", "bob", False, "", False, False),
    (None, "alice", False, "", False, False),
    ("alice", "", False, "", False, False),
    (None, "", False, "", False, False),
    ("", "", False, "", False, False),
    ("alice", "alice", False, winner.REFUSED, False, False),
    ("alice", "alice", True, winner.FAILED, False, False),
], ids=["one person, none known", "a person's folder, none known", "two people in a person's folder",
        "one person, a common copy", "a person's folder, a common copy", "two people", "no author",
        "no writer", "nobody", "nobody, empty", "one person's refused save", "a failed save in her folder"])
def test_only_a_first_contacts_copy_no_keep_took_before_takes_free_room_alone(
        author, writer, personal, missed, based, free_only):
    """With no common copy known, one known person's own two versions and a file
    of a person's folder, with no missed save, take free room alone. Every other
    loser makes room for itself."""
    for platform_won in (True, False):
        keep = winner.loser_to_keep(author, writer, platform_won, based=based, personal=personal,
                                    missed_save=missed)
        assert keep.free_only is free_only


@pytest.mark.parametrize(("author", "writer", "platform_won"), [
    ("alice", "alice", False), ("alice", "bob", False), ("alice", "alice", True), (None, "", False), ("", "", False)])
def test_a_failed_save_that_loses_is_named_for_its_writer_as_any_loser(author, writer, platform_won):
    """One person's failed save replaced by her own change there is no exception:
    it is named for its writer, as every loser is."""
    keep = winner.loser_to_keep(author, writer, platform_won, based=True, personal=False, missed_save=winner.FAILED)
    assert keep.side == ("satellite" if platform_won else "platform")
    assert keep.notify == ((writer if platform_won else author) or None)


@pytest.mark.parametrize(("received", "landed", "older"), [(5, 6, True), (6, 5, False), (5, 0, False), (5, 5, False)])
def test_a_report_is_older_than_a_push_whose_ack_came_after_it(received, landed, older):
    assert winner.report_is_older(received, landed) is older


@pytest.mark.parametrize(("report", "platform", "base", "is_"), [
    ("h1", "h1", "h1", winner.IN_STEP), ("h1", "h1", None, winner.IN_STEP), ("h1", "h1", "h0", winner.IN_STEP),
    ("h1", "h2", "h1", winner.ECHO), ("h1", None, "h1", winner.ECHO),
    ("h1", "h2", "h2", winner.LANDS), ("h1", "h2", "h0", winner.CROSSED), ("h1", "h2", None, winner.CROSSED),
    ("h1", None, None, winner.LANDS), ("h1", None, "h0", winner.LANDS)])
def test_what_a_report_of_a_write_is(report, platform, base, is_):
    """A report that names no time is never after a copy changed since."""
    assert winner.live_write(report, platform, base) == is_


@pytest.mark.parametrize(("machine", "offset", "is_"), [
    (102.1, 0.0, winner.LANDS), (102.0, 0.0, winner.CROSSED), (90.0, 0.0, winner.CROSSED),
    (100.0, 5.0, winner.LANDS), (10_000.0, None, winner.CROSSED)])
@pytest.mark.parametrize("base", ["h0", None], ids=["changed since", "never held"])
def test_a_report_over_a_copy_changed_since_lands_only_when_the_clocks_put_it_after(machine, offset, is_, base):
    """As a merge judges the two: else they crossed, and their compare decides.
    Over the copy the two last held it lands, whatever its time."""
    assert winner.live_write("h1", "h2", base, machine_mtime=machine, platform_mtime=100.0,
                             clock_offset=offset) == is_
    assert winner.live_write("h1", "h2", "h2", machine_mtime=machine, platform_mtime=100.0,
                             clock_offset=offset) == winner.LANDS


@pytest.mark.parametrize(("machine", "offset", "removed", "is_"), [
    (102.1, 0.0, None, winner.LANDS), (99.0, 0.0, None, winner.LANDS), (97.9, 0.0, None, winner.CROSSED),
    (None, 0.0, None, winner.CROSSED), (10_000.0, None, None, winner.CROSSED), (50.0, 0.0, 100.0, winner.LANDS)])
def test_a_report_of_a_file_the_platform_deleted_lands_only_when_it_outlives_the_delete(
        machine, offset, removed, is_):
    """As a merge judges the two: else they crossed, and their compare decides."""
    assert winner.live_write("h2", None, "h1", machine_mtime=machine, deleted_at=100.0, clock_offset=offset,
                             removed_there=removed) == is_
    assert winner.live_write("h1", None, "h1", machine_mtime=machine, deleted_at=100.0) == winner.ECHO


@pytest.mark.parametrize(("platform", "base", "removes"), [
    ("h1", "h1", True), ("h2", "h1", False), ("h1", None, False), (None, None, False), (None, "h1", False)])
def test_a_machines_delete_removes_the_copy_it_last_held(platform, base, removes):
    assert winner.machine_delete_removes(platform, base) is removes


@pytest.mark.parametrize(("platform", "base", "overwrites"), [
    ("h2", "h1", True), ("h2", None, True), ("h1", "h1", False), ("", "h1", False), ("", None, False)])
def test_a_write_overwrites_a_copy_the_machine_never_held(platform, base, overwrites):
    assert winner.overwrites_unseen(platform, base) is overwrites


@pytest.mark.parametrize(("safe", "asked", "common", "stays"), [
    (True, True, True, False), (True, False, False, False), (False, True, True, False),
    (False, True, False, True), (False, False, True, True), (False, False, False, True)])
def test_a_merges_delete_leaves_a_copy_that_would_be_lost(safe, asked, common, stays):
    assert winner.machine_copy_stays(safe, asked, common) is stays


@pytest.mark.parametrize(("lost", "tracked", "left", "lost_folder"), [
    (5, 5, 0, True), (4, 4, 0, False), (5, 6, 1, False), (50, 100, 50, True), (50, 101, 51, False),
    (49, 60, 11, False), (60, 60, 0, True), (1, 5, 0, True)])
def test_a_loss_in_the_shape_of_a_lost_folder(lost, tracked, left, lost_folder):
    assert winner.looks_like_a_lost_folder(lost, tracked, left) is lost_folder


@pytest.mark.parametrize(("path", "scope"), [
    ("workspace/a/b.md", "workspace"), ("users/alice/workspace/x.md", "users/alice"),
    ("knowledge/k.md", "knowledge"), ("users", "users")])
def test_the_folder_a_loss_is_counted_in(path, scope):
    assert winner.scope_of(path) == scope
