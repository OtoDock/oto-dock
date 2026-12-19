"""Watch the mode a sign-in file is written at: the mode of the file (or a
temporary file of its) at every write into its descriptor, with the
process's umask open to all, so a file created at the umask's mode and
narrowed afterwards shows."""

import contextlib
import os
import stat


@contextlib.contextmanager
def watch_sign_in_writes(monkeypatch, filename: str):
    seen: list[int] = []
    real_write = os.write

    def write(fd, data):
        if filename in os.readlink(f"/proc/self/fd/{fd}"):
            seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_write(fd, data)
    monkeypatch.setattr(os, "write", write)
    previous = os.umask(0)
    try:
        yield seen
    finally:
        os.umask(previous)
        monkeypatch.setattr(os, "write", real_write)


def holds_nothing(path) -> bool:
    """A name a session in a home must not find in its store: absent, or its
    neutral content (``session_homes.STORE_LEFTOVERS``)."""
    from pathlib import Path
    path = Path(path)
    return not path.exists() or path.read_text() == ("{}" if path.name == "hooks.json" else "")
