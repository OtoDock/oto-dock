"""An app's media links: which files a page may show, and the short-lived
addresses it shows them through.

A page in an app's frame cannot send a cookie, so it loads a workspace
video, audio file or picture through an address that carries a secret
(``api/apps/app_media.py`` serves it). This module holds the two things
that are not a gate: the table of INERT KINDS (what may ever be answered,
by the name and by the leading bytes) and the table of LINKS.

A link is made for one viewer, one app and one file by the viewer's own
signed-in page (``catalog``'s ``files.media``), and every request on it is
judged again by the same gates. Here it is only a lease:

- the address answers while its LEASE runs (``LEASE_S``); a new ask for the
  same viewer, app and file gives the lease again on the SAME address,
  lapsed or not, so a player's ``src`` never changes while it is used,
  except that the address names the file's VERSION: a browser keeps what it
  drew for an address, so a file rewritten under its name is answered under
  a new one (the same link, its lease and its secret);
- after ``MAX_LIFE_S`` from its birth an ask makes a new address, and the
  old one lives out the lease it has;
- the table is bounded per viewer and app, per app and in all; over a bound
  it drops lapsed links first, then pictures by last use, never one with an
  answer in flight.

In memory, one process: a restart forgets every link and the page asks
again. Nothing here is a secret worth keeping: the lock guards the table
because a link is made on a worker thread and found on the event loop.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import struct
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import islice
from typing import NamedTuple

LEASE_S = 120.0
MAX_LIFE_S = 1800.0
MAX_PER_VIEWER = 256
MAX_PER_APP = 4000
MAX_TOTAL = 20000
# How many files one ``files.media`` call may name.
BATCH_MAX = 32
# What the kind check reads from the opened file.
HEAD_BYTES = 64
# Dead links taken from the front of the table in one call, at most.
_SWEEP_MAX = 256
# At the whole table's bound a lapsed link is looked for among this many of
# the oldest links. When they are all live the whole table is read, once in
# ``SCAN_EVERY_S`` at most, and up to ``_SWEEP_MAX`` lapsed links go at once.
_OLDEST = 2048
SCAN_EVERY_S = 1.0

VIDEO, AUDIO, IMAGE, DOCUMENT = "video", "audio", "image", "document"
# What every document is answered as: a stream of bytes, always saved.
OCTET = "application/octet-stream"


# ── the kinds ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Kind:
    kind: str
    mime: str
    check: Callable[[bytes], bool]


def _starts(*magics: bytes) -> Callable[[bytes], bool]:
    return lambda head: head.startswith(magics)


def _riff(form: bytes) -> Callable[[bytes], bool]:
    return lambda head: head[:4] == b"RIFF" and head[8:12] == form


def _brands(head: bytes) -> list[bytes]:
    """The major and the compatible brands of a leading ``ftyp`` box, as
    far as the bytes read reach."""
    if len(head) < 12 or head[4:8] != b"ftyp":
        return []
    end = min(len(head), int.from_bytes(head[:4], "big"))
    return [head[8:12]] + [head[i:i + 4] for i in range(16, end - 3, 4)]


def _iso_media(head: bytes) -> bool:
    # QuickTime's own brand is a file not every browser plays, and the
    # platform's player converts it: never answered as MP4.
    brands = _brands(head)
    return bool(brands) and brands[0] != b"qt  "


def _avif(head: bytes) -> bool:
    return any(b in (b"avif", b"avis") for b in _brands(head))


def _mp3(head: bytes) -> bool:
    if head[:3] == b"ID3":
        return True
    # An MPEG audio frame header: eleven sync bits, a version that is not
    # the reserved one, and Layer III. A text file's byte-order mark
    # (FF FE) reads as Layer I and fails.
    return (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0
            and head[1] & 0x18 != 0x08 and head[1] & 0x06 == 0x02)


_EBML = _starts(b"\x1a\x45\xdf\xa3")
_OGG = _starts(b"OggS")

# The whole allowlist: what a browser plays or draws and can never run. No
# page, no SVG, no PDF, no script, no style sheet and no playlist (a browser
# follows what a playlist names) has a suffix here.
KINDS: dict[str, Kind] = {
    ".mp4": Kind(VIDEO, "video/mp4", _iso_media),
    ".m4v": Kind(VIDEO, "video/mp4", _iso_media),
    ".webm": Kind(VIDEO, "video/webm", _EBML),
    ".m4a": Kind(AUDIO, "audio/mp4", _iso_media),
    ".mp3": Kind(AUDIO, "audio/mpeg", _mp3),
    ".wav": Kind(AUDIO, "audio/wav", _riff(b"WAVE")),
    ".ogg": Kind(AUDIO, "audio/ogg", _OGG),
    ".oga": Kind(AUDIO, "audio/ogg", _OGG),
    ".opus": Kind(AUDIO, "audio/ogg", _OGG),
    ".flac": Kind(AUDIO, "audio/flac", _starts(b"fLaC")),
    ".weba": Kind(AUDIO, "audio/webm", _EBML),
    ".jpg": Kind(IMAGE, "image/jpeg", _starts(b"\xff\xd8\xff")),
    ".jpeg": Kind(IMAGE, "image/jpeg", _starts(b"\xff\xd8\xff")),
    ".png": Kind(IMAGE, "image/png", _starts(b"\x89PNG\r\n\x1a\n")),
    ".gif": Kind(IMAGE, "image/gif", _starts(b"GIF87a", b"GIF89a")),
    ".webp": Kind(IMAGE, "image/webp", _riff(b"WEBP")),
    ".avif": Kind(IMAGE, "image/avif", _avif),
}


# The documents an app's own media also holds, and only ever as a download
# (``api/apps/app_media.py``): never a page, never shown in an element. The
# three Office kinds are also told by their zip's own directory
# (``office_ok``). ``files.media`` never answers one.
_ZIP = _starts(b"PK\x03\x04")
_OOXML = "application/vnd.openxmlformats-officedocument."
DOCUMENTS: dict[str, Kind] = {
    ".pdf": Kind(DOCUMENT, "application/pdf", _starts(b"%PDF-")),
    ".docx": Kind(DOCUMENT, _OOXML + "wordprocessingml.document", _ZIP),
    ".xlsx": Kind(DOCUMENT, _OOXML + "spreadsheetml.sheet", _ZIP),
    ".pptx": Kind(DOCUMENT, _OOXML + "presentationml.presentation", _ZIP),
}
# The main part each Office kind's ``[Content_Types].xml`` must name. A
# template's and a macro-enabled file's main part is another type.
_MAIN_PART = {
    ".docx": _OOXML + "wordprocessingml.document.main+xml",
    ".xlsx": _OOXML + "spreadsheetml.sheet.main+xml",
    ".pptx": _OOXML + "presentationml.presentation.main+xml",
}
OLD_OFFICE = frozenset({".doc", ".xls", ".ppt"})
# The one container of the old formats, which is also what an Office file
# with a password is: from its first bytes the two are one.
_CFB = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
NOT_A_KIND = "not a video, an audio file, a picture or a document an app can hold"
OLD_FORMAT = "This file is in an old Office format. Save it as .docx, .xlsx or .pptx first."
LOCKED_OR_OLD = "Save this file again as .docx, .xlsx or .pptx, with no password."
HAS_MACROS = "This file has macros. Save it without them first."
NOT_ITS_NAME = "the file is not what its name says"


class MediaFile(NamedTuple):
    """A file a page may show, opened: the caller serves ``fd`` and closes it.
    ``title`` is a copy's own name in the app's record (a document is saved
    under it)."""
    fd: int
    stat: os.stat_result
    rel: str
    kind: str
    mime: str
    title: str = ""


def _suffix(name: str) -> str:
    leaf = name.rsplit("/", 1)[-1]
    dot = leaf.rfind(".")
    return leaf[dot:].lower() if dot > 0 else ""


def kind_of(name: str) -> Kind | None:
    """The kind a file's NAME claims; the bytes are judged by its ``check``."""
    return KINDS.get(_suffix(name))


def copy_kind_of(name: str) -> Kind | None:
    """The kind a file's NAME claims among what an app's own media holds:
    the inert kinds and the documents."""
    suffix = _suffix(name)
    return KINDS.get(suffix) or DOCUMENTS.get(suffix)


def copy_refusal(name: str, head: bytes) -> str:
    """Why a file named ``name`` whose first bytes are ``head`` is no copy
    an app's media may hold, "" when its kind and its head agree; the
    Office kinds also need ``office_ok``."""
    suffix = _suffix(name)
    if suffix in OLD_OFFICE:
        return OLD_FORMAT
    kind = copy_kind_of(name)
    if kind is None:
        return NOT_A_KIND
    if suffix in _MAIN_PART and head.startswith(_CFB):
        return LOCKED_OR_OLD
    return "" if kind.check(head) else NOT_ITS_NAME


# ── the zip of an Office file ───────────────────────────────────────────────

_EOCD = b"PK\x05\x06"
_EOCD_SEARCH = 65_557          # the end record (22 bytes) and the longest comment
# A zip64 locator: a reader that finds one just before the end record reads
# the directory the zip64 record names instead.
_ZIP64_LOCATOR = b"PK\x06\x07"
_ENTRIES_MAX = 4096
_DIRECTORY_MAX = 4 * 1024 * 1024
_TYPES_MAX = 256 * 1024
_TYPES_NAME = "[content_types].xml"
_MACRO_RE = re.compile(r"macroenabled|vbaproject|macrosheet")
_DECLARATION_RE = re.compile(r"<\?xml\s[^?]*\?>")
_ENCODING_RE = re.compile(r"""encoding\s*=\s*(["'])([^"']*)\1""")
# A Default or Override element of the content types, and one attribute of
# it: each element's attributes are read one after another, quote by quote.
_ELEMENT_RE = re.compile(r"<(?:override|default)\b([^<>]*)>")
_ATTRIBUTE_RE = re.compile(r"""\s+([a-z_:][a-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _types_text(raw: bytes) -> str | None:
    """The content types as every reader reads them, lowercased, or None
    when they hold what Office never writes and a reader could read as
    other than the plain text: anything but UTF-8, a character or entity
    reference, a comment, a DOCTYPE or a CDATA section, a processing
    instruction other than the XML declaration at the start, or a declared
    encoding other than UTF-8."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "&" in text or "<!" in text:
        return None
    if "<?" in text:
        declaration = _DECLARATION_RE.match(text)
        if declaration is None or "<?" in text[declaration.end():]:
            return None
        encoding = _ENCODING_RE.search(declaration.group(0))
        if encoding is not None and encoding.group(2).lower() != "utf-8":
            return None
    return text.lower()


def _content_types(body: str) -> set[str] | None:
    """The ``ContentType`` attribute's own value of every Default and
    Override element, or None when an element holds anything but plain
    attributes. A value counts only as such an attribute's, never where its
    letters stand inside another value."""
    named: set[str] = set()
    for element in _ELEMENT_RE.finditer(body):
        attributes = element.group(1)
        end = len(attributes.rstrip().removesuffix("/").rstrip())
        pos = 0
        while pos < end:
            found = _ATTRIBUTE_RE.match(attributes, pos)
            if found is None or found.end() > end:
                return None
            if found.group(1) == "contenttype":
                named.add((found.group(2) if found.group(2) is not None else found.group(3)).strip())
            pos = found.end()
    return named


def office_ok(fd: int, name: str) -> str:
    """Why the Office file open on ``fd`` (a ``.docx``, ``.xlsx`` or
    ``.pptx`` by ``name``) is refused, "" when its zip is the kind's own.
    The zip is read as a reader of the file reads it, never extracted, each
    bound before the work it bounds: the end record in the file's last
    bytes, its count and its size, one disk and no zip64 record or locator;
    the directory just before the end record, its counted entries filling
    it exactly; then one ``[Content_Types].xml``, stored or deflated, not
    encrypted, at most ``_TYPES_MAX`` either way, its stream ending within
    its bytes, read as plain text (``_types_text``), which names the kind's
    own main type and no macro part. The end record's comment ends where the
    file ends, the content types' local header agrees with the directory (its
    method, and its sizes unless a data descriptor carries them), a stored
    entry's two sizes are one, and the content types name one kind's main
    type alone."""
    main = _MAIN_PART.get(_suffix(name))
    if main is None:
        return ""
    size = os.fstat(fd).st_size
    start = max(0, size - _EOCD_SEARCH)
    tail = os.pread(fd, min(size, _EOCD_SEARCH), start)
    at = tail.rfind(_EOCD)
    if at < 0 or len(tail) - at < 22:
        return NOT_ITS_NAME
    disk, cd_disk, here, total, cd_size, cd_offset, comment = struct.unpack("<HHHHIIH", tail[at + 4:at + 22])
    if at + 22 + comment != len(tail):
        return NOT_ITS_NAME
    if disk or cd_disk or here != total or 0xFFFF in (here, total) or 0xFFFFFFFF in (cd_size, cd_offset):
        return NOT_ITS_NAME
    if total > _ENTRIES_MAX or cd_size > _DIRECTORY_MAX or cd_offset + cd_size != start + at:
        return NOT_ITS_NAME
    if start + at >= 20 and os.pread(fd, 4, start + at - 20) == _ZIP64_LOCATOR:
        return NOT_ITS_NAME
    directory = os.pread(fd, cd_size, cd_offset)
    types = []
    names: list[str] = []
    pos = 0
    for _ in range(total):
        if directory[pos:pos + 4] != b"PK\x01\x02" or pos + 46 > len(directory):
            return NOT_ITS_NAME
        (flags, method, packed, unpacked, n_len, x_len, c_len,
         local) = struct.unpack("<4xHH8xIIHHH8xI", directory[pos + 4:pos + 46])
        entry = directory[pos + 46:pos + 46 + n_len].decode("utf-8", "replace").lower()
        names.append(entry)
        if entry == _TYPES_NAME:
            types.append((flags, method, packed, unpacked, local))
        pos += 46 + n_len + x_len + c_len
    if pos != cd_size:
        return NOT_ITS_NAME
    if any(n.endswith("vbaproject.bin") for n in names):
        return HAS_MACROS
    if len(types) != 1:
        return NOT_ITS_NAME
    flags, method, packed, unpacked, local = types[0]
    if flags & 1 or method not in (0, 8) or packed > _TYPES_MAX or unpacked > _TYPES_MAX:
        return NOT_ITS_NAME
    if method == 0 and packed != unpacked:
        return NOT_ITS_NAME
    head = os.pread(fd, 30, local)
    if head[:4] != b"PK\x03\x04" or len(head) < 30:
        return NOT_ITS_NAME
    (_version, _flags, l_method, _time, _date, _crc, l_packed, l_unpacked,
     n_len, x_len) = struct.unpack("<HHHHHIIIHH", head[4:30])
    if l_method != method or ((l_packed or l_unpacked) and (l_packed, l_unpacked) != (packed, unpacked)):
        return NOT_ITS_NAME
    raw = os.pread(fd, packed, local + 30 + n_len + x_len)
    try:
        inflater = zlib.decompressobj(-15)
        text = raw if method == 0 else inflater.decompress(raw, _TYPES_MAX)
    except zlib.error:
        return NOT_ITS_NAME
    if method == 8 and (inflater.unconsumed_tail or not inflater.eof):
        return NOT_ITS_NAME
    body = _types_text(text)
    if body is None:
        return NOT_ITS_NAME
    if _MACRO_RE.search(body):
        return HAS_MACROS
    named = _content_types(body)
    if named is None or sum(1 for kind_main in _MAIN_PART.values() if kind_main in named) > 1:
        return NOT_ITS_NAME
    return "" if main in named else NOT_ITS_NAME


# ── the links ───────────────────────────────────────────────────────────────


class TableFull(Exception):
    """No room for a new link and nothing that may be dropped."""


# Where a link's file lives: a file a person's page asked for under a
# declared folder, or a copy in the app's own media its live server asked for.
FILE, APP = "file", "app"


@dataclass
class Link:
    secret: str
    app_id: str
    sub: str             # the viewer: a member's sub, or a visitor's key
    path: str            # the page's own argument, gated again at every request
    rel: str             # the place it resolved to when the link was made (a copy's name)
    kind: str
    born: float          # monotonic
    lease_until: float   # monotonic
    judged_at: int       # epoch second of the claim, or of the page's last ask
    used: float          # monotonic
    in_flight: int = 0
    source: str = FILE
    share_id: str = ""        # a visitor's link: the link it was made for
    password_tag: str = ""    # a visitor's: the link's password as the claim carried it

    def live(self, now: float) -> bool:
        return now < self.lease_until

    def key(self) -> tuple:
        if self.source == APP:
            return (APP, self.app_id, self.share_id, self.password_tag, self.sub, self.rel)
        return (FILE, self.app_id, self.sub, self.rel)

    def address(self, st: os.stat_result) -> str:
        """The path a page loads for the file as ``st`` found it. The secret
        is the ``t`` parameter, which the log queue's redaction removes from
        every line; the route reads nothing else. A visitor's address is
        relative to the link, whose own address the platform never keeps."""
        if self.share_id:
            return f"app-media?v={version(st)}&t={self.secret}"
        return f"/v1/apps/{self.app_id}/client/media?v={version(st)}&t={self.secret}"


def version(st: os.stat_result) -> str:
    """What changes in a file's address when the file is rewritten in place
    or replaced: its inode, size and modification time, hashed. No secret,
    and nothing a page cannot read."""
    seen = f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}".encode()
    return hashlib.blake2s(seen, digest_size=6).hexdigest()


_lock = threading.Lock()
_links: dict[str, Link] = {}                       # by secret, oldest first
_by_file: dict[tuple, str] = {}                    # Link.key() → secret
_by_viewer: dict[tuple[str, str], set[str]] = {}
_by_app: dict[str, set[str]] = {}
_by_link: dict[tuple[str, str], set[str]] = {}    # (app, share) → a link's visitors' secrets
_scanned_at = 0.0   # monotonic, the last read of the whole table for lapsed links


def _forget(link: Link) -> None:
    _links.pop(link.secret, None)
    key = link.key()
    if _by_file.get(key) == link.secret:
        del _by_file[key]
    if link.share_id:
        shared = _by_link.get((link.app_id, link.share_id))
        if shared is not None:
            shared.discard(link.secret)
            if not shared:
                del _by_link[(link.app_id, link.share_id)]
    viewer = (link.app_id, link.sub)
    mine = _by_viewer.get(viewer)
    if mine is not None:
        mine.discard(link.secret)
        if not mine:
            del _by_viewer[viewer]
    apps = _by_app.get(link.app_id)
    if apps is not None:
        apps.discard(link.secret)
        if not apps:
            del _by_app[link.app_id]


def _victim(held: Iterable[str], now: float) -> Link | None:
    """The link to drop for a new one: a lapsed one, else the picture used
    longest ago, else whatever was used longest ago. Never one with an
    answer in flight."""
    best: Link | None = None
    best_rank: tuple[int, float] | None = None
    for secret in held:
        link = _links.get(secret)
        if link is None or link.in_flight:
            continue
        rank = (0 if not link.live(now) else 1 if link.kind == IMAGE else 2, link.used)
        if best_rank is None or rank < best_rank:
            best, best_rank = link, rank
    return best


def _lapsed(links: Iterable[Link], now: float) -> Iterator[Link]:
    return (link for link in links if not link.live(now) and not link.in_flight)


def _drop(victim: Link | None) -> None:
    if victim is None:
        raise TableFull
    _forget(victim)


def _make_room(app_id: str, sub: str, now: float, share_id: str = "") -> None:
    # Links past their life sit at the front (the table is in birth order).
    for _ in range(_SWEEP_MAX):
        first = next(iter(_links.values()), None)
        if first is None or now - first.born < MAX_LIFE_S or first.live(now) or first.in_flight:
            break
        _forget(first)
    mine = _by_viewer.get((app_id, sub))
    if mine is not None and len(mine) >= MAX_PER_VIEWER:
        _drop(_victim(mine, now))
    # The visitors of one link hold one viewer's share of the app's places,
    # so a link's visitors never crowd a member out.
    shared = _by_link.get((app_id, share_id)) if share_id else None
    if shared is not None and len(shared) >= MAX_PER_VIEWER:
        _drop(_victim(shared, now))
    held = _by_app.get(app_id)
    if held is not None and len(held) >= MAX_PER_APP:
        # For the app's sake a person gives up a lapsed link of anyone or a
        # link of their own, never a link another person's page still uses.
        lapsed = next((link for link in map(_links.get, held)
                       if link is not None and not link.live(now) and not link.in_flight), None)
        _drop(lapsed or _victim(_by_viewer.get((app_id, sub), ()), now))
    if len(_links) >= MAX_TOTAL:
        # Only a lapsed link is dropped for another app's sake.
        lapsed = next(_lapsed(islice(_links.values(), _OLDEST), now), None)
        if lapsed is not None:
            _forget(lapsed)
            return
        global _scanned_at
        if now - _scanned_at < SCAN_EVERY_S:
            raise TableFull
        _scanned_at = now
        found = list(islice(_lapsed(_links.values(), now), _SWEEP_MAX))
        if not found:
            raise TableFull
        for link in found:
            _forget(link)


def issue(app_id: str, sub: str, path: str, rel: str, kind: str) -> tuple[Link, int]:
    """The link for this viewer, app and file with a fresh lease, and the
    seconds that lease runs: the same address while the link is younger
    than its life, a new one after. ``TableFull`` when there is no room."""
    with _lock:
        now = time.monotonic()
        key = (FILE, app_id, sub, rel)
        link = _links.get(_by_file.get(key, ""))
        # Close to its end an address is not given again: the lease left
        # would be too short to play on, so the new address starts now and
        # the old one lives out what it has.
        if link is None or now - link.born >= MAX_LIFE_S - LEASE_S / 2:
            _make_room(app_id, sub, now)
            link = Link(secret=secrets.token_urlsafe(32), app_id=app_id, sub=sub, path=path,
                        rel=rel, kind=kind, born=now, lease_until=now, judged_at=0, used=now)
            _links[link.secret] = link
            _by_file[key] = link.secret
            _by_viewer.setdefault((app_id, sub), set()).add(link.secret)
            _by_app.setdefault(app_id, set()).add(link.secret)
        # The lease as a length first: read back as ``lease_until - now`` a
        # whole lease falls just under itself in floating point.
        lease = min(LEASE_S, link.born + MAX_LIFE_S - now)
        link.lease_until = now + lease
        link.judged_at = int(time.time())
        link.path = path
        return link, max(1, int(lease))


def issue_app(app_id: str, name: str, kind: str, *, viewer_key: str, judged_at: int,
              share_id: str = "", password_tag: str = "") -> tuple[Link, int]:
    """The link of one copy of the app's own media for one viewer: a member
    (``viewer_key`` their sub) or a link's visitor (``share_id``, the
    password tag the visitor's claim carried, ``viewer_key`` their app
    session or the link). A link is never rewritten to another link or
    password: a differing one makes a new address. ``judged_at`` is the
    claim's ``iat``. ``TableFull`` when there is no room."""
    with _lock:
        now = time.monotonic()
        probe = Link(secret="", app_id=app_id, sub=viewer_key, path=name, rel=name, kind=kind, born=now,
                     lease_until=now, judged_at=judged_at, used=now, source=APP, share_id=share_id,
                     password_tag=password_tag)
        link = _links.get(_by_file.get(probe.key(), ""))
        if link is None or now - link.born >= MAX_LIFE_S - LEASE_S / 2:
            _make_room(app_id, viewer_key, now, share_id)
            probe.secret = secrets.token_urlsafe(32)
            link = probe
            _links[link.secret] = link
            _by_file[link.key()] = link.secret
            _by_viewer.setdefault((app_id, viewer_key), set()).add(link.secret)
            _by_app.setdefault(app_id, set()).add(link.secret)
            if share_id:
                _by_link.setdefault((app_id, share_id), set()).add(link.secret)
        lease = min(LEASE_S, link.born + MAX_LIFE_S - now)
        link.lease_until = now + lease
        link.judged_at = judged_at
        return link, max(1, int(lease))


def find(secret: str, app_id: str) -> Link | None:
    """The link ``secret`` names on ``app_id`` while its lease runs."""
    with _lock:
        link = _links.get(secret)
        now = time.monotonic()
        if link is None or link.app_id != app_id or not link.live(now):
            return None
        link.used = now
        return link


def find_shared(secret: str) -> Link | None:
    """The visitor's link ``secret`` names while its lease runs: one made
    for a link, never a member's."""
    with _lock:
        link = _links.get(secret)
        now = time.monotonic()
        if link is None or not link.share_id or not link.live(now):
            return None
        link.used = now
        return link


def enter(link: Link) -> None:
    """Count one answer in flight on the link: the table keeps it meanwhile."""
    with _lock:
        link.in_flight += 1


def leave(link: Link) -> None:
    with _lock:
        link.in_flight = max(0, link.in_flight - 1)


def drop_person(sub: str) -> None:
    """Every link of a person whose sign-ins ended."""
    with _lock:
        for link in [link for link in _links.values() if link.sub == sub]:
            _forget(link)


def drop_name(app_id: str, name: str) -> int:
    """Every link of one copy of the app's media that a person removed."""
    with _lock:
        gone = [link for link in _links.values()
                if link.app_id == app_id and link.source == APP and link.rel == name]
        for link in gone:
            _forget(link)
        return len(gone)


def drop_app(app_id: str) -> int:
    """Every link of an app that was unpinned or purged."""
    with _lock:
        gone = [_links[s] for s in list(_by_app.get(app_id, ())) if s in _links]
        for link in gone:
            _forget(link)
        return len(gone)


def reset() -> None:
    """Forget everything (the tests' clean start)."""
    global _scanned_at
    with _lock:
        _scanned_at = 0.0
        _links.clear()
        _by_file.clear()
        _by_viewer.clear()
        _by_app.clear()
        _by_link.clear()
