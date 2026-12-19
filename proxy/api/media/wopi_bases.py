"""What a document's file answers the editor, and the bytes each open
document was built from: the WOPI ids, the answered times, the bases and the
save check, read by the WOPI routes (``api.media.wopi``)."""

import base64
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from services.media.media_pipeline import HOST_CACHE_SEGMENT

logger = logging.getLogger("otodock")


# file_path namespace for version-pinned preview snapshots
# (services/media/preview_snapshots.py): "<ns>/<chat_id>/<snapshot_id>".
# The leading dot keeps it disjoint from every agent slug, so a snapshot
# file_id can never collide with (or traverse into) an agent tree.
_SNAPSHOT_NS = ".preview-snapshots"


def encode_file_id(relative_path: str) -> str:
    """Base64url-encode a relative file path for use as WOPI file_id."""
    return base64.urlsafe_b64encode(relative_path.encode()).decode().rstrip("=")


def decode_file_id(file_id: str) -> str:
    """Decode base64url file_id back to a relative file path."""
    padded = file_id + "=" * (4 - len(file_id) % 4)
    return base64.urlsafe_b64decode(padded).decode()


# Collabora keys a loaded document by its WOPISrc path, so two ids of one
# file are two documents: a load after a new push of the file gets a fresh
# document read from the stored bytes, while the loads after one push share
# a document (co-editing kept). The live loads of a file (the pane's, the
# workspace tab's) carry its newest push's document generation after a
# newline. The bare id (the path alone) is every chat-level record's (the
# event, the listing, the versions, the dashboard's file id, the
# file_updated match) and the frame of a file no push was noted for.
_GENERATION_RE = re.compile(r"[0-9]{1,20}")


def encode_wopi_id(relative_path: str, generation: int = 0) -> str:
    """The WOPI file id of a path, keyed by a push ``generation`` when one
    is given, zero being the bare id."""
    return encode_file_id(f"{relative_path}\n{generation}" if generation else relative_path)


def decode_wopi_id(file_id: str) -> tuple[str, int]:
    """``(path, generation)`` of a WOPI file id: a text with no newline is a
    bare id (generation 0), any other names the part before its LAST
    newline, the part after it being 1 to 20 ASCII digits. The routes then
    compare the path by equality with the token's ``file_path``, so a token
    opens exactly its own path, bare or keyed, and nothing beneath it.
    ``ValueError`` on an id that does not decode or whose suffix is not a
    generation."""
    try:
        raw = decode_file_id(file_id)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("undecodable file id") from exc
    path, sep, suffix = raw.rpartition("\n")
    if not sep:
        return raw, 0
    if not _GENERATION_RE.fullmatch(suffix):
        raise ValueError("not a generation-keyed file id")
    return path, int(suffix)


def snapshot_rel_path(chat_id: str, snapshot_id: str) -> str:
    """The token file_path / file_id payload for a preview snapshot."""
    return f"{_SNAPSHOT_NS}/{chat_id}/{snapshot_id}"


def _last_modified(mtime: float) -> str:
    """The ``LastModifiedTime`` text: ISO 8601 UTC at whole seconds.
    Collabora keeps the text it saw last and sends it back on its next
    PutFile as ``X-COOL-WOPI-Timestamp``."""
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(mtime))


# The LastModifiedTime answered per file id, with the size, mtime and hash
# of the bytes it was answered for. A file rewritten with the same bytes (a
# satellite pull, a fan-out echo, a no-op copy) gets a new mtime without
# changing; answering that mtime would make Collabora report a change and
# the save check below refuse a good save, so the same bytes keep their
# text. Files past the hash cap always answer their own mtime. A document on a
# computer has no cap (``_hash_cap``).
_STABLE_TIMES_MAX = 4096


_HASH_MAX_BYTES = 100 * 1024 * 1024


_stable_times: OrderedDict[str, tuple[str, int, int, str]] = OrderedDict()


_stable_times_lock = threading.Lock()  # the worker threads of the WOPI routes share it


def _sha256_fd(fd: int) -> str:
    h = hashlib.sha256()
    offset = 0
    while True:
        chunk = os.pread(fd, 1024 * 1024, offset)
        if not chunk:
            return h.hexdigest()
        h.update(chunk)
        offset += len(chunk)


def _hash_cap(file_id: str) -> int | None:
    """The size past which a file's bytes are not hashed. None for a document on
    a computer (the host cache): its pane's save is judged by the bytes it was
    built from at any size, and the sync's own limit bounds such a file."""
    try:
        path, _generation = decode_wopi_id(file_id)
    except ValueError:
        return _HASH_MAX_BYTES
    return None if path.partition("/")[0] == HOST_CACHE_SEGMENT else _HASH_MAX_BYTES


def _stable_last_modified(file_id: str, fd: int, st: os.stat_result) -> tuple[str, str | None]:
    """``(LastModifiedTime, sha256)`` this host answers for the file open at
    ``fd`` (CheckFileInfo, PutFile's answer and the save check share it):
    the recorded text while the bytes are the ones it was answered for, else
    the file's own mtime, recorded. The hash is None past the cap. Blocking:
    a worker-thread call."""
    with _stable_times_lock:
        entry = _stable_times.get(file_id)
        if entry is not None and entry[1] == st.st_size and entry[2] == st.st_mtime_ns:
            _stable_times.move_to_end(file_id)
            return entry[0], entry[3]
        cap = _hash_cap(file_id)
        if cap is not None and st.st_size > cap:
            _stable_times.pop(file_id, None)
            return _last_modified(st.st_mtime), None
    digest = _sha256_fd(fd)
    text = entry[0] if entry is not None and entry[1] == st.st_size and entry[3] == digest \
        else _last_modified(st.st_mtime)
    with _stable_times_lock:
        _stable_times[file_id] = (text, st.st_size, st.st_mtime_ns, digest)
        _stable_times.move_to_end(file_id)
        while len(_stable_times) > _STABLE_TIMES_MAX:
            _stable_times.popitem(last=False)
        _pend(file_id, "answer", answer=text, answer_size=st.st_size, answer_mtime_ns=st.st_mtime_ns,
              answer_hash=digest)
    return text, digest


def _answer_seconds(text: str) -> int | None:
    """Whole UTC seconds of a LastModifiedTime text (this host's or the one
    Collabora sends back): ISO 8601 with an optional fraction and a ``Z`` or
    an offset; a text with no offset reads as UTC. None when unreadable."""
    try:
        dt = datetime.fromisoformat(text.strip())
    except (ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() // 1)


# The hash of the bytes each open document was built from, per file id:
# recorded when Collabora fetches the file (GetFile) and when a save lands.
# A view that joins an open document answers its CheckFileInfo with the
# file's current time, and Collabora sends that time back on its next save,
# so after a write the timestamp alone stops telling once another view has
# joined (a second device, a teammate). A save whose file no longer holds
# these bytes is refused too. Kept across a restart in the store
# (``prime``, ``persist``). A document past the hash cap is noted as such
# (``_PAST_CAP``), apart from one whose bytes are not known, with the size and
# mtime of the file it was built from (``_base_stats``). A document on a
# computer is never past it.
_doc_bases: OrderedDict[str, str] = OrderedDict()
_base_stats: OrderedDict[str, tuple[int, int]] = OrderedDict()


_PAST_CAP = "past the cap"


def _note_doc_base(file_id: str, digest: str | None, stat: tuple[int, int] | None = None) -> None:
    """The bytes ``file_id``'s document is built from now (None: not known),
    with the ``(size, mtime_ns)`` of the file that holds them when known."""
    with _stable_times_lock:
        _base_stats.pop(file_id, None)
        if digest is None:
            _doc_bases.pop(file_id, None)
        else:
            _doc_bases[file_id] = digest
            _doc_bases.move_to_end(file_id)
            while len(_doc_bases) > _STABLE_TIMES_MAX:
                _doc_bases.popitem(last=False)
            if stat is not None:
                _base_stats[file_id] = stat
                while len(_base_stats) > _STABLE_TIMES_MAX:
                    _base_stats.popitem(last=False)
        _pend(file_id, "base", base_hash=digest, base_size=stat[0] if stat else None,
              base_mtime_ns=stat[1] if stat else None)


def _doc_base(file_id: str) -> str | None:
    with _stable_times_lock:
        return _doc_bases.get(file_id)


def _base_stat(file_id: str) -> tuple[int, int] | None:
    """The ``(size, mtime_ns)`` of the file ``file_id``'s document was built
    from, when known."""
    with _stable_times_lock:
        return _base_stats.get(file_id)


def _built_from(file_id: str, current: "_Answer") -> bool:
    """Whether the file as it is now holds the bytes ``file_id``'s document was
    built from: by their hash, or past the hash cap by the size and mtime the
    file had then. False when nothing is known."""
    base = _doc_base(file_id)
    if base is None:
        return False
    if base == _PAST_CAP:
        return _base_stat(file_id) == (current[1].st_size, current[1].st_mtime_ns)
    return current[2] is not None and current[2] == base


# Memory's changes not yet written to the store, per (file id, kind), the
# newest of each: the route that made them writes them (``persist``).
_pending: OrderedDict[tuple[str, str], dict] = OrderedDict()
# The ids whose stored row memory has read in this process, bounded like the
# tables above: an id the store lacks is read once.
_primed: OrderedDict[str, None] = OrderedDict()
_store_warned = 0.0


def _pend(file_id: str, kind: str, **values: object) -> None:
    """Under ``_stable_times_lock``: memory's change to write, stamped now."""
    _pending[(file_id, kind)] = {"file_id": file_id, "kind": kind, "at": time.time(), **values}
    _pending.move_to_end((file_id, kind))
    while len(_pending) > _STABLE_TIMES_MAX:
        _pending.popitem(last=False)


def _prime_from(file_id: str, row: dict | None) -> None:
    """Memory takes ``file_id``'s stored base and answer, each only where
    memory has none: one noted meanwhile is newer."""
    with _stable_times_lock:
        _primed[file_id] = None
        _primed.move_to_end(file_id)
        while len(_primed) > _STABLE_TIMES_MAX:
            _primed.popitem(last=False)
        if row is None:
            return
        if row.get("base_hash") and file_id not in _doc_bases:
            _doc_bases[file_id] = row["base_hash"]
            if row.get("base_size") is not None and row.get("base_mtime_ns") is not None:
                _base_stats[file_id] = (int(row["base_size"]), int(row["base_mtime_ns"]))
        if row.get("answer") and row.get("answer_hash") and file_id not in _stable_times:
            _stable_times[file_id] = (str(row["answer"]), int(row["answer_size"]), int(row["answer_mtime_ns"]),
                                      str(row["answer_hash"]))


def _warn_store(what: str, exc: BaseException) -> None:
    global _store_warned
    now = time.monotonic()
    if now - _store_warned >= 60.0:
        _store_warned = now
        logger.warning("WOPI: the documents' bases could not be %s (%s)", what, type(exc).__name__)


async def prime(file_id: str) -> None:
    """Read ``file_id``'s stored base and answer into memory, once per process:
    before a route reads them. A store that cannot be read primes nothing, and
    the check answers as with nothing known; it is asked again next time."""
    with _stable_times_lock:
        if file_id in _primed:
            return
    import psycopg

    from storage.files import db_document_bases
    from storage.pg import run_db_fast
    try:
        row = await run_db_fast(db_document_bases.get, file_id)
    except psycopg.Error as exc:
        _warn_store("read", exc)
        return
    _prime_from(file_id, row)


async def persist(file_id: str, agent: str) -> None:
    """Write memory's changes of ``file_id`` to the store before the route
    answers, on the fast lane (one row by its key): a restart right after the
    answer finds them. ``agent`` is the pass's agent claim. A store that
    cannot be written changes no answer."""
    with _stable_times_lock:
        items = [_pending.pop(key) for key in [k for k in _pending if k[0] == file_id]]
    if not items:
        return
    import psycopg

    from storage.files import db_document_bases
    from storage.pg import run_db_fast
    try:
        await run_db_fast(db_document_bases.put, agent, items)
    except psycopg.Error as exc:
        _warn_store("written", exc)


def _note_saved_base(file_id: str, body: bytes, stat: tuple[int, int] | None = None) -> str | None:
    """A landed save: its bytes are the document's base now, ``stat`` the
    saved file's ``(size, mtime_ns)``; returns their hash (None past the
    cap). Blocking (the hash): a worker-thread call."""
    cap = _hash_cap(file_id)
    digest = hashlib.sha256(body).hexdigest() if cap is None or len(body) <= cap else None
    _note_doc_base(file_id, digest if digest is not None else _PAST_CAP, stat)
    return digest


_bad_timestamp_warned: OrderedDict[str, None] = OrderedDict()


def _warn_bad_timestamp(file_id: str, header: str) -> None:
    if file_id in _bad_timestamp_warned:
        return
    _bad_timestamp_warned[file_id] = None
    while len(_bad_timestamp_warned) > 512:
        _bad_timestamp_warned.popitem(last=False)
    logger.warning("WOPI PutFile: unreadable X-COOL-WOPI-Timestamp %r, saved without the check", header[:64])


_Answer = tuple[str, os.stat_result, str | None]  # (LastModifiedTime, stat, sha256)


def _conflict(file_id: str, header: str, current: _Answer | None,
              request: Request, rel: str) -> Response | None:
    """The save check: a save whose ``X-COOL-WOPI-Timestamp`` names another
    second than the file's current answer, whose file no longer holds the
    bytes its document was built from, or whose file is gone since, is
    answered 409 ``{"COOLStatusCode": 1010}`` and writes nothing, so
    Collabora asks the person to discard their edits or overwrite. None
    lets the save go."""
    header_seconds = _answer_seconds(header)
    if header_seconds is None:
        _warn_bad_timestamp(file_id, header)
        if current is None:
            return None
    if current is not None:
        same_time = header_seconds is None or _answer_seconds(current[0]) == header_seconds
        base = _doc_base(file_id)
        same_bytes = base is None or current[2] is None or current[2] == base
        if same_time and same_bytes:
            return None
    if request.headers.get("X-COOL-WOPI-IsExitSave", "").lower() == "true":
        # The last editor has left: nobody can answer the dialog, so the save
        # route keeps these edits in the Recover bin (``wopi_files``).
        logger.warning(
            "WOPI PutFile refused: %s changed since it was loaded; the closing "
            "editor's save (%s bytes) goes to the Recover bin",
            rel.rsplit("/", 1)[-1], request.headers.get("content-length", "?"),
        )
    elif _refusal_news(file_id):
        # A view of an earlier version keeps retrying while its dialog is
        # open (every few seconds): one line a minute per document.
        logger.info("WOPI PutFile refused: %s changed since it was loaded", rel.rsplit("/", 1)[-1])
    return JSONResponse({"COOLStatusCode": 1010}, status_code=409)


_refusals_logged: OrderedDict[str, float] = OrderedDict()


_REFUSAL_LOG_EVERY_S = 60.0


def _refusal_news(file_id: str) -> bool:
    """True when a refused save of this document is worth a line now."""
    now = time.monotonic()
    last = _refusals_logged.get(file_id)
    if last is not None and now - last < _REFUSAL_LOG_EVERY_S:
        return False
    _refusals_logged[file_id] = now
    _refusals_logged.move_to_end(file_id)
    while len(_refusals_logged) > 512:
        _refusals_logged.popitem(last=False)
    return True
