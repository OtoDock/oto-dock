"""The one hash of a file (``core/file_hash.py``) and what its cache trusts."""

import hashlib
import logging
import os
import time

import pytest

from core import file_hash
from core.file_hash import HashCache

DATA = os.urandom(2 * 1024 * 1024 + 5)


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _settled(path, data=b"one", at=None):
    """A file whose time is past the racy window, and the listing of it."""
    path.write_bytes(data)
    at = at or time.time() - 60
    os.utime(path, (at, at))
    return os.lstat(path)


def _opens(path, log):
    def open_listed():
        log.append(path)
        fd = os.open(path, os.O_RDONLY)
        return fd, os.fstat(fd)
    return open_listed


@pytest.mark.parametrize("has_pread", [True, False], ids=["pread", "seek and read"])
@pytest.mark.parametrize("data", [b"", b"x", DATA], ids=["empty", "one", "large"])
def test_a_descriptor_is_hashed_whole_and_left_where_it_stood(tmp_path, monkeypatch, data, has_pread):
    """Windows has no ``pread``."""
    if not has_pread:
        monkeypatch.delattr(os, "pread")
    (tmp_path / "f").write_bytes(data)
    fd = os.open(tmp_path / "f", os.O_RDONLY)
    try:
        os.lseek(fd, 1, os.SEEK_SET)
        assert file_hash.hash_fd(fd) == _sha(data)
        assert os.lseek(fd, 0, os.SEEK_CUR) == 1
    finally:
        os.close(fd)


def test_a_path_that_is_no_regular_file_is_refused_without_waiting(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    for name in ("pipe", "", "gone"):
        with pytest.raises(OSError):
            file_hash.hash_path(tmp_path / name)


@pytest.mark.parametrize(("text", "known"), [
    (_sha(b"a"), True), ("sha256:" + "ab" * 31, False), ("sha256:zz", False), ("ab" * 32, False),
    ("", False), (None, False)])
def test_what_is_a_hash(text, known):
    assert (file_hash.digest_of(text) is not None) is known


def test_a_library_row_is_the_hash_without_its_word():
    assert "sha256:" + file_hash.bare(_sha(b"a")) == _sha(b"a")


def test_an_unchanged_file_is_read_once(tmp_path):
    cache, opened = HashCache(), []
    st = _settled(tmp_path / "f")
    for _ in range(3):
        assert cache.listed(tmp_path / "f", st, _opens(tmp_path / "f", opened))[0] == _sha(b"one")
    assert len(opened) == 1


@pytest.mark.parametrize("change", ["size", "time", "inode", "change time"])
def test_a_file_whose_status_moved_is_read_again(tmp_path, change):
    cache, opened, path = HashCache(), [], tmp_path / "f"
    st = _settled(path)
    cache.listed(path, st, _opens(path, opened))
    if change == "size":
        _settled(path, b"longer", at=st.st_mtime)
    elif change == "time":
        os.utime(path, (st.st_atime, st.st_mtime - 1))
    elif change == "inode":
        _settled(tmp_path / "g", b"two", at=st.st_mtime)
        os.replace(tmp_path / "g", path)
    else:
        # A same-size rewrite that puts the time back, past the clock's tick.
        while os.lstat(path).st_ctime_ns == st.st_ctime_ns:
            with open(path, "r+b") as fh:
                fh.write(b"two")
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    got, _st = cache.listed(path, os.lstat(path), _opens(path, opened))
    assert len(opened) == 2 and got == _sha(path.read_bytes())


def test_a_file_of_this_moment_is_read_every_time(tmp_path):
    """Two writes of one size inside one tick of the clock look alike."""
    cache, opened, path = HashCache(), [], tmp_path / "f"
    path.write_bytes(b"one")
    for _ in range(2):
        cache.listed(path, os.lstat(path), _opens(path, opened))
    assert len(opened) == 2


@pytest.mark.parametrize("when", ["before the read", "in the read"])
def test_a_file_that_changes_under_the_read_is_not_remembered(tmp_path, monkeypatch, when):
    cache, path = HashCache(), tmp_path / "f"
    st = _settled(path)
    real = file_hash.hash_fd

    def grows(fd):
        out = real(fd)
        if when == "in the read":
            with open(path, "ab") as fh:
                fh.write(b"!")
        return out

    def open_listed():
        if when == "before the read":
            with open(path, "ab") as fh:
                fh.write(b"!")
        fd = os.open(path, os.O_RDONLY)
        return fd, os.fstat(fd)

    monkeypatch.setattr(file_hash, "hash_fd", grows)
    cache.listed(path, st, open_listed)
    assert not cache.entries


def test_the_descriptor_is_closed_when_the_read_fails(tmp_path, monkeypatch):
    path = tmp_path / "f"
    st = _settled(path)
    held = []

    def open_listed():
        held.append(os.open(path, os.O_RDONLY))
        return held[0], os.fstat(held[0])

    def broken(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(file_hash, "hash_fd", broken)
    with pytest.raises(OSError):
        HashCache().listed(path, st, open_listed)
    with pytest.raises(OSError):
        os.fstat(held[0])


def test_a_primed_hash_is_trusted_and_a_forgotten_one_is_not(tmp_path):
    cache, opened, path = HashCache(), [], tmp_path / "f"
    st = _settled(path)
    cache.prime(path, _sha(b"told"), path.lstat())
    assert cache.listed(path, st, _opens(path, opened))[0] == _sha(b"told") and not opened
    cache.forget(path)
    cache.forget(tmp_path / "never seen")
    assert cache.listed(path, st, _opens(path, opened))[0] == _sha(b"one")


def test_a_prime_of_what_is_no_hash_or_no_file_is_nothing(tmp_path):
    cache = HashCache()
    cache.prime(tmp_path / "gone", _sha(b"a"), tmp_path.lstat())
    (tmp_path / "f").write_bytes(b"one")
    cache.prime(tmp_path / "f", "not-a-hash", tmp_path.lstat())
    assert not cache.entries


def test_the_oldest_hash_goes_when_the_cache_is_full_and_it_says_so_once(tmp_path, caplog):
    cache = HashCache(max_entries=2)
    with caplog.at_level(logging.INFO, logger="otodock.file-hash"):
        for name in ("a", "b", "c", "d"):
            _settled(tmp_path / name)
            cache.prime(tmp_path / name, _sha(b"one"), (tmp_path / name).lstat())
    assert list(cache.entries) == [str(tmp_path / "c"), str(tmp_path / "d")]
    assert len(caplog.records) == 1


@pytest.mark.parametrize("since", ["another file", "a write", "nothing but its name"])
def test_a_hash_is_recorded_for_the_file_that_was_written_alone(tmp_path, since):
    """Between the write and the record another writer may be there."""
    cache, staged, path = file_hash.HashCache(), tmp_path / "staged", tmp_path / "f"
    staged.write_bytes(b"mine")
    wrote = staged.lstat()
    staged.rename(path)
    if since == "another file":
        (tmp_path / "other").write_bytes(b"them")
        os.utime(tmp_path / "other", ns=(wrote.st_mtime_ns, wrote.st_mtime_ns))
        (tmp_path / "other").rename(path)
    elif since == "a write":
        path.write_bytes(b"them")
        os.utime(path, ns=(wrote.st_mtime_ns + 1, wrote.st_mtime_ns + 1))
    cache.prime(path, _sha(b"mine"), wrote)
    assert (str(path) in cache.entries) is (since == "nothing but its name")
