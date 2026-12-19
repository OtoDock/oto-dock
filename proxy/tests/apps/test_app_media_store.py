"""An app's own media beside its data folder (``services/apps/app_media_store``).

Load-bearing: a put copies exactly the file the dialog showed and records
the folder it came through before the copy takes its name; a copy the record
does not list is never opened or listed; a record missing beside copies,
unreadable or malformed counts as a folder no pick opens; the folder and its
copies are opened with no link followed; a purge removes the folder.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import struct
import threading
import time
import zipfile
import zlib

import pytest

import config
from services.apps import app_media_store as store, media_links, releases
from storage import database as task_store

AGENT = "media-agent"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 40


@pytest.fixture
def row(tmp_path, monkeypatch):
    agents = tmp_path / "agents"
    (agents / AGENT / "workspace" / "films").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(store.app_quota, "put_refusal", lambda r, size: "")
    return {"id": "app-1", "agent": AGENT, "username": "", "slug": "studio"}


def _film(name: str = "cut.mp4", extra: bytes = b"film") -> tuple[int, os.stat_result]:
    path = config.AGENTS_DIR / AGENT / "workspace" / "films" / name
    path.write_bytes(MP4 + extra)
    fd = os.open(path, os.O_RDONLY)
    return fd, os.fstat(fd)


def _put(row, name: str = "cut.mp4", extra: bytes = b"film") -> dict:
    fd, st = _film(name, extra)
    try:
        return store.put(row, fd, st, title=name, folder="workspace/films", by="u1")
    finally:
        os.close(fd)


def test_a_put_copies_the_file_beside_the_data_folder_and_records_its_folder(row):
    out = _put(row)
    assert out["kind"] == "video" and out["title"] == "cut.mp4" and store.NAME_RE.fullmatch(out["name"])
    folder = store.media_dir(row)
    assert folder.parent == releases.data_root(config.get_agent_dir(AGENT), "")
    assert folder.name == "studio.media" and (folder / out["name"]).read_bytes() == MP4 + b"film"
    copies = store.read_index(row)
    assert copies[out["name"]]["folder"] == "workspace/films" and copies[out["name"]]["by"] == "u1"
    assert store.sources(row) == ("workspace/films",)
    assert store.list_media(row) == [{"name": out["name"], "kind": "video", "size": len(MP4) + 4,
                                      "title": "cut.mp4"}]
    media = store.open_copy(row, out["name"])
    os.close(media.fd)
    assert media.kind == "video" and media.rel == out["name"]


def test_a_copy_that_would_leave_the_free_disk_floor_is_refused(row, monkeypatch):
    asked = []
    monkeypatch.setattr(store.disk_floor, "leaves_floor", lambda path, incoming: asked.append(incoming) or False)
    with pytest.raises(ValueError, match="Not enough free disk space"):
        _put(row)
    assert asked == [len(MP4) + 4] and store.list_media(row) == []


def test_a_file_that_changes_while_it_is_copied_is_refused_and_leaves_nothing(row):
    fd, st = _film()
    try:
        # The file grows under the open descriptor: the copy reads past what
        # the dialog showed and is refused.
        (config.AGENTS_DIR / AGENT / "workspace" / "films" / "cut.mp4").write_bytes(MP4 + b"film and more")
        with pytest.raises(ValueError, match="The file changed"):
            store.put(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    finally:
        os.close(fd)
    fd, st = _film(extra=b"filmfilm")
    try:
        os.truncate(config.AGENTS_DIR / AGENT / "workspace" / "films" / "cut.mp4", len(MP4))
        with pytest.raises(ValueError, match="The file changed"):
            store.put(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    finally:
        os.close(fd)
    folder = store.media_dir(row)
    assert [p.name for p in folder.iterdir()] == [store.INDEX_NAME] and store.read_index(row) == {}
    assert store.sources(row) == ()                     # a copy that failed counts for no rule


def test_a_copy_counts_for_the_manager_rule_from_its_start(row, monkeypatch):
    real, seen = store._copy_exactly, []

    def copying(*a):
        seen.append(store.sources(row))
        return real(*a)

    monkeypatch.setattr(store, "_copy_exactly", copying)
    _put(row)
    assert seen == [("workspace/films",)]


def test_only_a_copy_the_record_lists_is_opened_or_listed(row):
    out = _put(row)
    stray = store.media_dir(row) / "AAAAAAAAAAAAAAAAAAAAAA.mp4"
    stray.write_bytes(MP4)
    with pytest.raises(ValueError, match="no such media file"):
        store.open_copy(row, stray.name)
    assert [c["name"] for c in store.list_media(row)] == [out["name"]]
    for name in ("../x.mp4", "index.json", "", out["name"] + "/x"):
        with pytest.raises(ValueError):
            store.open_copy(row, name)


@pytest.mark.parametrize("damage", ["absent", "unreadable", "malformed"])
def test_a_record_that_cannot_be_read_counts_as_a_folder_no_pick_opens(row, damage):
    _put(row)
    index = store.media_dir(row) / store.INDEX_NAME
    if damage == "absent":
        index.unlink()
    elif damage == "unreadable":
        index.write_text("{not json")
    else:
        index.write_text(json.dumps({"copies": {"x.mp4": {"kind": "video"}}}))
    assert store.sources(row) == (store.UNKNOWN_SOURCE,)
    with pytest.raises(ValueError, match="cannot be read"):
        store.list_media(row)
    with pytest.raises(ValueError, match="cannot be read"):
        _put(row, "next.mp4")


def test_the_folder_and_a_copy_are_opened_with_no_link_followed(row, tmp_path):
    out = _put(row)
    folder = store.media_dir(row)
    target = tmp_path / "elsewhere.mp4"
    target.write_bytes(MP4)
    (folder / out["name"]).unlink()
    (folder / out["name"]).symlink_to(target)
    with pytest.raises(ValueError):
        store.open_copy(row, out["name"])
    other = {**row, "slug": "linked", "id": "app-2"}
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    store.media_dir(other).symlink_to(elsewhere)
    assert store.sources(other) == (store.UNKNOWN_SOURCE,)
    with pytest.raises(ValueError, match="cannot be read"):
        _put(other)
    assert list(elsewhere.iterdir()) == []


def test_a_remove_drops_the_copy_and_an_entry_whose_file_is_gone(row):
    first, second = _put(row), _put(row, "b.mp4")
    store.remove(row, first["name"], by="u1")
    assert not (store.media_dir(row) / first["name"]).exists()
    (store.media_dir(row) / second["name"]).unlink()
    assert store.sources(row) == ("workspace/films",)
    store.remove(row, second["name"], by="u1")
    assert store.read_index(row) == {} and store.sources(row) == ()
    with pytest.raises(ValueError, match="no such media file"):
        store.remove(row, second["name"], by="u1")


def test_a_stale_copy_in_progress_and_an_unlisted_file_are_swept(row):
    _put(row)
    folder = store.media_dir(row)
    left = folder / f"{store.TEMP_PREFIX}0123456789abcdef"
    stray = folder / "AAAAAAAAAAAAAAAAAAAAAA.mp4"
    for p in (left, stray):
        p.write_bytes(b"x")
        old = time.time() - store.STALE_S - 10
        os.utime(p, (old, old))
    _put(row, "b.mp4")
    assert not left.exists() and not stray.exists()


# A held copy's own size: no other copy of these tests has it.
HELD = b"held-held"


class _Held:
    """A copy held in the middle of its bytes until the test lets it go."""

    def __init__(self, monkeypatch, fail: bool = False):
        self.inside, self.go, self.fail = threading.Event(), threading.Event(), fail
        real = store._copy_exactly

        def copying(src, dst, size, version, key=None):
            if size == len(MP4) + len(HELD):
                self.inside.set()
                assert self.go.wait(10)
                if self.fail:
                    raise ValueError(store.CHANGED)
            return real(src, dst, size, version, key)

        monkeypatch.setattr(store, "_copy_exactly", copying)

    def start(self, row) -> tuple[threading.Thread, list]:
        fd, st = _film("held.mp4", HELD)
        copy = store.begin(row, fd, st, title="held.mp4", folder="workspace/films", by="u1")
        os.close(fd)
        out: list = []

        def run():
            try:
                store.finish(copy)
                out.append("whole")
            except ValueError as e:
                out.append(str(e))

        t = threading.Thread(target=run)
        t.start()
        assert self.inside.wait(10)
        return t, [copy, out]


def test_a_copy_s_bytes_hold_no_lock_and_a_removal_or_a_second_copy_runs_beside_them(row, monkeypatch):
    other = _put(row, "other.mp4")
    held = _Held(monkeypatch)
    t, (copy, out) = held.start(row)
    assert not store._lock(row).locked(), "the bucket's lock was held by the bytes"
    beside: list = []
    worker = threading.Thread(target=lambda: beside.extend([store.remove(row, other["name"], by="u1"),
                                                           _put(row, "second.mp4")]))
    worker.start()
    worker.join()
    assert len(beside) == 2
    held.go.set()
    t.join(10)
    assert out == ["whole"]
    assert sorted(c["title"] for c in store.list_media(row)) == ["held.mp4", "second.mp4"]


@pytest.mark.parametrize("end", ["purge", "remove all", "removal"])
def test_a_copy_that_lost_its_place_while_it_ran_writes_nothing_back(row, monkeypatch, end):
    held = _Held(monkeypatch)
    t, (copy, out) = held.start(row)
    if end == "removal":
        store.remove(row, copy.name, by="u1")
    else:
        store.remove_all(row)
    held.go.set()
    t.join(10)
    assert out == [store.REMOVED_WHILE]
    if end == "removal":
        assert store.read_index(row) == {} and [p.name for p in store.media_dir(row).iterdir()] == ["index.json"]
    else:
        assert not store.media_dir(row).exists()


def test_a_copy_that_fails_after_a_removal_or_beside_another_copy_touches_only_its_own_entry(row, monkeypatch):
    held = _Held(monkeypatch, fail=True)
    t, (copy, out) = held.start(row)
    store.remove_all(row)
    held.go.set()
    t.join(10)
    # Its own failure came after the removal, which is what it answers.
    assert out == [store.REMOVED_WHILE] and not store.media_dir(row).exists()
    held = _Held(monkeypatch, fail=True)
    t, (copy, out) = held.start(row)
    second = _put(row, "second.mp4")
    held.go.set()
    t.join(10)
    assert out == [store.CHANGED]
    assert [c["name"] for c in store.list_media(row)] == [second["name"]]


def test_the_storage_check_and_the_disk_floor_count_the_copies_still_running(row, monkeypatch):
    held = _Held(monkeypatch)
    t, _ = held.start(row)
    first = len(MP4) + len(HELD)
    second = len(MP4) + len(b"film")
    monkeypatch.setattr(store.app_quota, "put_refusal",
                        lambda r, size: "with the copy, the storage would reach" if size > second else "")
    with pytest.raises(ValueError, match="the storage would reach"):
        _put(row)
    # Another app of the same bucket counts the running copy too, an app of
    # another bucket does not.
    with pytest.raises(ValueError, match="the storage would reach"):
        _put({**row, "id": "app-2", "slug": "reel"})
    assert _put({**row, "id": "app-3", "slug": "reel", "username": "ann"})["kind"] == "video"
    monkeypatch.setattr(store.app_quota, "put_refusal", lambda r, size: "")
    monkeypatch.setattr(store.disk_floor, "leaves_floor", lambda path, incoming: incoming <= second)
    with pytest.raises(ValueError, match="free disk"):
        _put(row)
    held.go.set()
    t.join(10)
    assert first > 0 and _put(row)["kind"] == "video"


def test_the_wait_answers_from_the_record_first(row, monkeypatch):
    held = _Held(monkeypatch)
    t, (copy, out) = held.start(row)
    assert store.copy_state(row, copy.name) == {"state": "copying"}
    with pytest.raises(ValueError, match="still being copied"):
        store.open_copy(row, copy.name)
    assert store.list_media(row) == []
    assert store.sources(row) == ("workspace/films",)
    held.go.set()
    t.join(10)
    whole = store.copy_state(row, copy.name)
    assert whole["state"] == "whole" and whole["title"] == "held.mp4"
    # A process that forgot every outcome (a restart) still answers whole.
    store._failed.clear()
    assert store.copy_state(row, copy.name)["state"] == "whole"
    assert store.copy_state(row, "AAAAAAAAAAAAAAAAAAAAAA.mp4") == {"state": "gone"}


def test_a_failed_copy_is_answered_failed_while_remembered_then_gone(row, monkeypatch):
    held = _Held(monkeypatch, fail=True)
    t, (copy, out) = held.start(row)
    held.go.set()
    t.join(10)
    assert store.copy_state(row, copy.name) == {"state": "failed", "reason": store.CHANGED}
    store._failed.clear()
    assert store.copy_state(row, copy.name) == {"state": "gone"}


def test_an_entry_no_running_copy_owns_counts_for_nothing_and_the_next_write_takes_it_out(row, monkeypatch):
    held = _Held(monkeypatch)
    t, (copy, out) = held.start(row)
    with store._running_guard:
        owned = dict(store._running)
        store._running.clear()                           # as a restart leaves it
    try:
        assert store.sources(row) == () and store.held(row).count == 0 and store.list_media(row) == []
        assert store.copy_state(row, copy.name) == {"state": "gone"}
        later = _put(row, "later.mp4")
        assert copy.name not in store.read_index(row) and later["name"] in store.read_index(row)
    finally:
        with store._running_guard:
            store._running.update(owned)
        held.go.set()
        t.join(10)


def test_a_copy_s_file_is_made_under_the_lock_and_a_removal_before_its_bytes_answers_so(row, monkeypatch):
    real, locked = store.safe_fs.open_beneath, []

    def opening(root, rel, *a, **k):
        if store.TEMP_PREFIX in rel:
            locked.append(store._lock(row).locked())
        return real(root, rel, *a, **k)

    monkeypatch.setattr(store.safe_fs, "open_beneath", opening)
    fd, st = _film()
    copy = store.begin(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    os.close(fd)
    assert locked == [True]
    assert (store.media_dir(row) / copy.temp.rsplit("/", 1)[-1]).is_file()
    store.remove_all(row)
    with pytest.raises(ValueError) as stopped:
        store.finish(copy)
    assert str(stopped.value) == store.REMOVED_WHILE and not store.media_dir(row).exists()
    assert store.copy_state(row, copy.name) == {"state": "failed", "reason": store.REMOVED_WHILE}


@pytest.mark.parametrize("code, sentence", [(errno.EDQUOT, store.STORAGE_FULL), (errno.ENOSPC, store.NO_DISK),
                                            (errno.EIO, store.FAILED)])
def test_a_copy_stopped_by_the_storage_limit_or_a_full_disk_says_which(row, monkeypatch, code, sentence):
    def full(*a, **k):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(store, "_copy_exactly", full)
    with pytest.raises(ValueError) as stopped:
        _put(row)
    assert str(stopped.value) == sentence
    assert store.list_media(row) == [] and [p.name for p in store.media_dir(row).iterdir()] == [store.INDEX_NAME]


def test_a_reader_counts_a_copy_the_moment_its_entry_is_written(row, monkeypatch):
    real, seen = store._write_index, []

    def write(r, copies):
        real(r, copies)
        if any(e.get("copying") for e in copies.values()):
            seen.append(store.held(r).count)

    monkeypatch.setattr(store, "_write_index", write)
    _put(row)
    assert seen == [1]


def _cut(row) -> store.Copy:
    """A copy a stop cut between its first byte and its end: its entry and its
    temporary file stay, and no copy of this process owns them."""
    fd, st = _film("cut-short.mp4")
    copy = store.begin(row, fd, st, title="cut-short.mp4", folder="workspace/films", by="u1")
    os.close(fd)
    key = (*store._place(row), copy.name)
    store._release(copy, key)
    return copy


def test_a_removal_takes_away_what_a_cut_copy_left(row):
    other = _put(row, "other.mp4")
    copy = _cut(row)
    temp = store.media_dir(row) / copy.temp.rsplit("/", 1)[-1]
    assert temp.exists()
    store.remove(row, other["name"], by="u1")
    assert not temp.exists()
    assert [p.name for p in store.media_dir(row).iterdir()] == [store.INDEX_NAME]


def test_a_cut_copy_s_temporary_file_goes_at_the_next_copy_with_no_hour_to_wait(row):
    copy = _cut(row)
    temp = store.media_dir(row) / copy.temp.rsplit("/", 1)[-1]
    _put(row, "next.mp4")
    assert not temp.exists()


def test_a_second_copy_s_start_keeps_the_temporary_file_a_running_copy_writes(row, monkeypatch):
    held = _Held(monkeypatch)
    t, (copy, out) = held.start(row)
    temp = store.media_dir(row) / copy.temp.rsplit("/", 1)[-1]
    _put(row, "beside.mp4")
    assert temp.exists()
    held.go.set()
    t.join(10)
    assert out == ["whole"]


def test_a_copy_that_fails_at_its_last_step_takes_its_file_away(row, monkeypatch):
    real, failed = store._write_index, []

    def write(r, copies):
        if not failed and copies and not any(e.get("copying") for e in copies.values()):
            failed.append(True)
            raise OSError(errno.EIO, "the record could not be written")
        real(r, copies)

    monkeypatch.setattr(store, "_write_index", write)
    with pytest.raises(ValueError) as stopped:
        _put(row)
    assert failed and str(stopped.value) == store.FAILED
    assert [p.name for p in store.media_dir(row).iterdir()] == [store.INDEX_NAME]
    assert store.list_media(row) == []


def test_a_failed_duplicate_of_the_source_takes_the_copy_s_marks_back(row, monkeypatch):
    fd, st = _film()

    def no_more(_fd):
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(store.os, "dup", no_more)
    try:
        with pytest.raises(OSError):
            store.begin(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    finally:
        os.close(fd)
    with store._running_guard:
        assert not store._running and not store._temps
    assert store.read_index(row) == {}


def test_a_copy_whose_entry_went_before_its_turn_copies_no_byte(row, monkeypatch):
    fd, st = _film()
    copy = store.begin(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    os.close(fd)
    store.remove(row, copy.name, by="u1")
    calls: list = []
    monkeypatch.setattr(store, "_copy_exactly", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError) as stopped:
        store.finish(copy)
    assert str(stopped.value) == store.REMOVED_WHILE and calls == []
    assert [p.name for p in store.media_dir(row).iterdir()] == [store.INDEX_NAME]


def test_a_copy_no_lane_takes_is_taken_back_at_once(row):
    fd, st = _film()
    copy = store.begin(row, fd, st, title="cut.mp4", folder="workspace/films", by="u1")
    os.close(fd)
    assert store.abandon(copy) == store.FAILED
    assert store.held(row).count == 0 and store.read_index(row) == {}
    assert [p.name for p in store.media_dir(row).iterdir()] == [store.INDEX_NAME]
    with store._running_guard:
        assert not store._running and not store._temps


def test_the_storage_limit_refuses_a_put(row, monkeypatch):
    monkeypatch.setattr(store.app_quota, "put_refusal", lambda r, size: "with the copy, the storage would reach")
    with pytest.raises(ValueError, match="the storage would reach"):
        _put(row)


def test_a_purge_removes_the_media_folder_and_a_hard_unpin_keeps_it(tmp_path, monkeypatch):
    from services.apps import app_lifecycle
    agents = tmp_path / "agents"
    (agents / AGENT / "workspace" / "films").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(store.app_quota, "put_refusal", lambda r, size: "")
    from storage.agents import agent_store
    if not agent_store.get_agent(AGENT):
        agent_store.create_agent(AGENT, "Media", created_by="user-admin")
    row = task_store.upsert_app(AGENT, "", None, "studio", title="Studio", rel_path="workspace/apps/studio",
                                kind="folder")
    _put(row)
    assert store.media_dir(row).is_dir()
    asyncio.run(app_lifecycle.purge(row))
    assert not store.media_dir(row).exists()


def test_a_user_delete_removes_the_media_of_that_person_s_apps(tmp_path, monkeypatch):
    from services.apps import app_lifecycle
    from storage.agents import agent_store
    agents = tmp_path / "agents"
    (agents / AGENT / "users" / "ann" / "workspace" / "films").mkdir(parents=True)
    (agents / AGENT / "workspace" / "films").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(store.app_quota, "put_refusal", lambda r, size: "")
    if not agent_store.get_agent(AGENT):
        agent_store.create_agent(AGENT, "Media", created_by="user-admin")
    task_store.upsert_user("ann-sub", "ann@test.com", "Ann", "member")
    row = task_store.upsert_app(AGENT, "ann", "ann-sub", "studio", title="Studio",
                                rel_path="users/ann/workspace/apps/studio", kind="folder")
    _put(row)
    assert store.media_dir(row).is_dir()
    assert asyncio.run(app_lifecycle.remove_user_app_dirs("ann-sub")) == 1
    assert not store.media_dir(row).exists()


# ── documents ──────────────────────────────────────────────────────────────

_X = "application/vnd.openxmlformats-officedocument."
MAIN = {".docx": ("word/document.xml", _X + "wordprocessingml.document.main+xml"),
        ".xlsx": ("xl/workbook.xml", _X + "spreadsheetml.sheet.main+xml"),
        ".pptx": ("ppt/presentation.xml", _X + "presentationml.presentation.main+xml")}


def _office(suffix: str, *, main_type: str = "", extra: tuple[str, ...] = (), types_name: str = "[Content_Types].xml",
            twice: bool = False) -> bytes:
    part, ctype = MAIN[suffix]
    types = (f'<Types><Override PartName="/{part}" ContentType="{main_type or ctype}"/></Types>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(types_name, types)
        if twice:
            z.writestr("[content_types].XML", types)
        z.writestr(part, "<x/>")
        for name in extra:
            z.writestr(name, "x")
    return out.getvalue()


def _office_ok(tmp_path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    fd = os.open(path, os.O_RDONLY)
    try:
        return media_links.copy_refusal(name, os.pread(fd, 64, 0)) or media_links.office_ok(fd, name)
    finally:
        os.close(fd)


@pytest.mark.parametrize("suffix", [".docx", ".xlsx", ".pptx"])
def test_an_office_file_is_told_by_its_zip_s_own_main_part(tmp_path, suffix):
    assert _office_ok(tmp_path, "a" + suffix, _office(suffix)) == ""
    other = ".xlsx" if suffix != ".xlsx" else ".docx"
    assert _office_ok(tmp_path, "b" + suffix, _office(other)) == media_links.NOT_ITS_NAME
    template = MAIN[suffix][1].replace(".main+xml", ".template.main+xml").replace("document.template", "template")
    assert _office_ok(tmp_path, "c" + suffix, _office(suffix, main_type=template)) == media_links.NOT_ITS_NAME


def test_an_office_file_with_macros_or_a_password_is_refused_with_its_own_sentence(tmp_path):
    macro = _X + "wordprocessingml.document.macroEnabled.main+xml"
    assert _office_ok(tmp_path, "m.docx", _office(".docx", main_type=macro)) == media_links.HAS_MACROS
    assert _office_ok(tmp_path, "v.docx", _office(".docx", extra=("word/vbaProject.bin",))) == media_links.HAS_MACROS
    cfb = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    assert _office_ok(tmp_path, "p.docx", cfb) == media_links.LOCKED_OR_OLD
    assert _office_ok(tmp_path, "old.doc", cfb) == media_links.OLD_FORMAT
    assert _office_ok(tmp_path, "list.csv", b"a,b") == media_links.NOT_A_KIND


def test_an_office_zip_past_a_bound_or_not_plain_is_refused(tmp_path, monkeypatch):
    good = _office(".docx")
    assert _office_ok(tmp_path, "twice.docx", _office(".docx", twice=True)) == media_links.NOT_ITS_NAME
    # The end record's count, before the directory is read.
    monkeypatch.setattr(media_links, "_ENTRIES_MAX", 1)
    assert _office_ok(tmp_path, "many.docx", good) == media_links.NOT_ITS_NAME
    monkeypatch.setattr(media_links, "_ENTRIES_MAX", 4096)
    at = good.rfind(b"PK\x05\x06")
    zip64 = good[:at + 8] + b"\xff\xff\xff\xff" + good[at + 12:]
    assert _office_ok(tmp_path, "z64.docx", zip64) == media_links.NOT_ITS_NAME
    cd = good.find(b"PK\x01\x02")
    locked = good[:cd + 8] + b"\x01\x00" + good[cd + 10:]
    assert _office_ok(tmp_path, "locked.docx", locked) == media_links.NOT_ITS_NAME


DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'


def _types(*overrides: str, before: str = "", inside: str = "") -> str:
    part, ctype = MAIN[".docx"]
    rows = "".join(f'<Override PartName="/word/p{i}.xml" ContentType="{t}"/>' for i, t in enumerate(overrides))
    return f'{before}<Types>{inside}<Override PartName="/{part}" ContentType="{ctype}"/>{rows}</Types>'


def _zip(entries: list[tuple[str, bytes, bytes, int, int, bytes]], *, total: int | None = None,
         gap: bytes = b"") -> bytes:
    """A zip written by hand: ``(name, data, packed, method, unpacked, comment)``
    per entry, so a test can make the directory say what it wants."""
    body, directory = b"", b""
    for name, data, packed, method, unpacked, comment in entries:
        n = name.encode()
        crc = zlib.crc32(data)
        directory += (b"PK\x01\x02" + struct.pack("<HHHHHHIIIHHHHHII", 20, 20, 0, method, 0, 0, crc, len(packed),
                                                   unpacked, len(n), 0, len(comment), 0, 0, 0, len(body))
                      + n + comment)
        body += b"PK\x03\x04" + struct.pack("<HHHHHIIIHH", 20, 0, method, 0, 0, crc, len(packed), unpacked,
                                             len(n), 0) + n + packed
    count = len(entries) if total is None else total
    return (body + directory + gap
            + b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, count, count, len(directory), len(body), 0))


def _deflated(text: bytes, end: bool = True) -> bytes:
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(text) + packer.flush(zlib.Z_FINISH if end else zlib.Z_SYNC_FLUSH)


def _docx(types: str | bytes, *, extra: tuple = (), stored: bool = False, **kw) -> bytes:
    raw = types.encode() if isinstance(types, str) else types
    first = (("[Content_Types].xml", raw, raw, 0, len(raw), b"") if stored
             else ("[Content_Types].xml", raw, _deflated(raw), 8, len(raw), b""))
    return _zip([first, ("word/document.xml", b"<w/>", b"<w/>", 0, 4, b""), *extra], **kw)


def test_an_office_file_s_content_types_are_read_as_plain_text(tmp_path):
    macro = _X + "wordprocessingml.document.macroEnabled.main+xml"
    for good in (_types(), DECLARATION + _types(), "\ufeff" + DECLARATION + _types()):
        assert _office_ok(tmp_path, "good.docx", _docx(good)) == "", good
    # Each spells a macro type in a way the plain text does not show.
    refused = {
        "reference": _types(macro.replace("macroEnabled", "macroEnabl&#101;d")),
        "comment": _types(macro.replace("macroEnabled", "macro<!-- -->Enabled")),
        "doctype": '<!DOCTYPE Types [<!ENTITY m "macroEnabled">]>' + _types(macro.replace("macroEnabled", "&m;")),
        "second instruction": DECLARATION + "<?x?>" + _types(macro.replace("macroEnabled", "macro<?y?>Enabled")),
        "declared encoding": '<?xml version="1.0" encoding="UTF-7"?>' + _types(macro.replace("macroEnabled",
                                                                                            "macro+AEU-nabled")),
    }
    for why, text in refused.items():
        assert _office_ok(tmp_path, "x.docx", _docx(text)) == media_links.NOT_ITS_NAME, why
    assert _office_ok(tmp_path, "w.docx", _docx(_types().encode("utf-16"))) == media_links.NOT_ITS_NAME


def test_an_office_file_s_main_type_counts_only_as_a_content_type(tmp_path):
    main = MAIN[".docx"][1]
    elsewhere = f'<Types><Override PartName="/{main}" ContentType="application/xml"/></Types>'
    assert _office_ok(tmp_path, "x.docx", _docx(elsewhere)) == media_links.NOT_ITS_NAME
    assert _office_ok(tmp_path, "y.docx", _docx(_types())) == ""


def test_an_office_zip_s_directory_is_read_as_a_reader_reads_it(tmp_path):
    macro_part = ("word/vbaProject.bin", b"x", b"x", 0, 1, b"")
    assert _office_ok(tmp_path, "whole.docx", _docx(_types(), extra=(macro_part,))) == media_links.HAS_MACROS
    # The end record counts fewer entries than the directory holds.
    assert _office_ok(tmp_path, "short.docx", _docx(_types(), extra=(macro_part,), total=2)) == media_links.NOT_ITS_NAME
    # Bytes between the directory and the end record.
    assert _office_ok(tmp_path, "gap.docx", _docx(_types(), gap=b"\0" * 16)) == media_links.NOT_ITS_NAME
    # A zip64 locator just before the end record, in the last entry's comment.
    locator = b"PK\x06\x07" + struct.pack("<IQI", 0, 0, 1)
    tail = ("word/styles.xml", b"<s/>", b"<s/>", 0, 4, locator)
    assert _office_ok(tmp_path, "z64.docx", _docx(_types(), extra=(tail,))) == media_links.NOT_ITS_NAME
    assert _office_ok(tmp_path, "plain.docx", _docx(_types(), extra=(tail[:5] + (b"note",),))) == ""


def test_an_office_file_s_content_types_end_within_their_bytes_and_their_bounds(tmp_path, monkeypatch):
    raw = _types().encode()
    cut = _zip([("[Content_Types].xml", raw, _deflated(raw, end=False), 8, len(raw), b""),
                ("word/document.xml", b"<w/>", b"<w/>", 0, 4, b"")])
    assert _office_ok(tmp_path, "cut.docx", cut) == media_links.NOT_ITS_NAME
    good = _docx(_types())
    monkeypatch.setattr(media_links, "_DIRECTORY_MAX", 64)
    assert _office_ok(tmp_path, "dir.docx", good) == media_links.NOT_ITS_NAME
    monkeypatch.setattr(media_links, "_DIRECTORY_MAX", 4 * 1024 * 1024)
    monkeypatch.setattr(media_links, "_TYPES_MAX", len(raw) - 1)
    assert _office_ok(tmp_path, "big.docx", _docx(_types(), stored=True)) == media_links.NOT_ITS_NAME
    # Declared small, inflating past the bound.
    padded = _types(inside=" " * 4000).encode()
    monkeypatch.setattr(media_links, "_TYPES_MAX", 2000)
    bomb = _zip([("[Content_Types].xml", padded, _deflated(padded), 8, 300, b""),
                 ("word/document.xml", b"<w/>", b"<w/>", 0, 4, b"")])
    assert _office_ok(tmp_path, "bomb.docx", bomb) == media_links.NOT_ITS_NAME


def test_an_office_zip_s_end_record_ends_where_the_file_ends(tmp_path):
    good = _docx(_types())
    assert _office_ok(tmp_path, "good.docx", good) == ""
    # A comment the end record counts and the file does not hold.
    assert _office_ok(tmp_path, "short.docx", good[:-2] + struct.pack("<H", 5)) == media_links.NOT_ITS_NAME


def test_an_office_zip_s_content_types_agree_with_their_local_header(tmp_path):
    raw = _types().encode()
    stored_two_sizes = _zip([("[Content_Types].xml", raw, raw, 0, len(raw) + 3, b""),
                             ("word/document.xml", b"<w/>", b"<w/>", 0, 4, b"")])
    assert _office_ok(tmp_path, "two.docx", stored_two_sizes) == media_links.NOT_ITS_NAME
    good = _docx(_types())
    local_size = good[:18] + struct.pack("<I", struct.unpack("<I", good[18:22])[0] + 1) + good[22:]
    assert _office_ok(tmp_path, "local.docx", local_size) == media_links.NOT_ITS_NAME
    local_method = good[:8] + struct.pack("<H", 0) + good[10:]
    assert _office_ok(tmp_path, "method.docx", local_method) == media_links.NOT_ITS_NAME
    # A data descriptor carries the sizes: the local header holds none.
    described = good[:18] + b"\0" * 8 + good[26:]
    assert _office_ok(tmp_path, "described.docx", described) == ""


def test_an_office_file_s_content_types_are_read_attribute_by_attribute(tmp_path):
    part, main = MAIN[".docx"]
    inside = f"""<Types><Override PartName="/{part}" Note='ContentType="{main}"' ContentType="application/xml"/></Types>"""
    assert _office_ok(tmp_path, "inside.docx", _docx(inside)) == media_links.NOT_ITS_NAME
    stray = f'<Types><Override PartName="/{part}" ContentType="{main}" stray/></Types>'
    assert _office_ok(tmp_path, "stray.docx", _docx(stray)) == media_links.NOT_ITS_NAME
    quoted = (f"<Types><Default Extension='xml' ContentType='application/xml'/>"
              f"<Override PartName='/{part}' ContentType='{main}' /></Types>")
    assert _office_ok(tmp_path, "quoted.docx", _docx(quoted)) == ""


def test_an_office_file_that_names_two_kinds_main_types_is_refused(tmp_path):
    assert _office_ok(tmp_path, "both.docx", _docx(_types(MAIN[".xlsx"][1]))) == media_links.NOT_ITS_NAME


def test_a_pdf_and_an_office_file_are_copies_of_kind_document(row):
    films = config.AGENTS_DIR / AGENT / "workspace" / "films"
    for name, data in (("brief.pdf", b"%PDF-1.7\n%\xe2\xe3\n" + b"0" * 64), ("plan.docx", _office(".docx"))):
        (films / name).write_bytes(data)
        fd = os.open(films / name, os.O_RDONLY)
        try:
            out = store.put(row, fd, os.fstat(fd), title=name, folder="workspace/films", by="u1")
        finally:
            os.close(fd)
        assert out["kind"] == "document" and out["name"].endswith(name[name.rfind("."):])
        media = store.open_copy(row, out["name"])
        os.close(media.fd)
        assert (media.kind, media.title) == ("document", name)
