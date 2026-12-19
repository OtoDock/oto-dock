"""Trust in a community catalog: its signed list and the folders the list names.

Each catalog's ``registry.json`` carries ``catalog`` (which of the three it
is), ``sequence`` (a number that only grows, one per publication) and
``signature`` (the key id and an Ed25519 signature over ``signed_message``).
Each entry of a list whose entries are folders carries ``files_sha256``, the
hash ``files_sha256`` takes of the folder as the platform's own extractors
unpack it. The publish signs with OtoDock's catalog key; an install verifies
with the public halves in ``CATALOG_KEYS``.

Every error inside a check is a refusal (``CatalogRefused``), never an
exception a caller could read as "unreachable". The signed bytes and the
folder hash are a wire contract with every released install: a change here
makes them refuse every catalog.

The platform's fetches take a list from an address of OtoDock's catalog
repositories only through ``accepted`` (the raw list) and ``snapshot`` (the
list inside a tarball, before any member is read), and a folder only through
``checked_entry_folder``. A list below the number this install keeps is not
used; a refusal is recorded and the admins are told once per catalog and
kept number. An address of the install's own is read unchecked.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.community.template_sig import canonical, sha256_text

logger = logging.getLogger("otodock.catalog-trust")

CATALOGS = ("mcps", "skills", "agents")
# The lists whose entries are folders, and how an entry names its folder.
FOLDER_LISTS: dict[str, tuple[str, ...]] = {"mcps": ("mcps",), "skills": ("skills",), "agents": ("agents", "apps")}
SIGNED_KEYS = ("catalog", "sequence", "signature")
FILES_KEY = "files_sha256"
MESSAGE_PREFIX = b"OtoDock catalog list v1\n"
REGISTRY_FILE = "registry.json"

# The public halves OtoDock's catalogs are signed with, by key id (the first
# 16 hex of the SHA-256 of the raw public key), base64url without padding.
# At most two at a time: the key and its spare, or the key and its successor
# for one release. A release that drops a key id stops trusting it.
CATALOG_KEYS: dict[str, str] = {
    "a1a010f0d9aa64fe": "bxyKHZ22PN-0xzsoO4skvpEhEP2S-OEFSUWbECm8qCM",
    "de2f3ca89ea4f04b": "WOmyqRedRqjOn4Qwa39YzmCHPUOiW0ee8Qxh3tgka6o",
}

# Whether the platform's own fetches check the catalogs. The release gate's
# live check of the published lists runs only for a commit where it is true.
# No fetch reads it: the fetches always check.
PLATFORM_CHECKS = True

# GitHub's hosts a catalog is read from. An address on one of them whose
# repository is one of OtoDock's three catalogs is OtoDock's, whatever its
# ref and form; any other address is the install's own.
GITHUB_HOSTS = frozenset({"raw.githubusercontent.com", "api.github.com", "codeload.github.com", "github.com"})
OTODOCK_REPOSITORIES = frozenset({"community-mcps", "community-skills", "community-agents"})

# The platform settings this module alone writes: the kept number of each
# catalog per key id, and the mark of the refusals the admins were told.
SEQUENCE_KEY_PREFIX = "catalog_sequence_"
TOLD_MARK = "catalog_refusals_told"

# RFC 8785 holds for integers within an IEEE double's exact range.
MAX_EXACT_INTEGER = 2**53 - 1
_KEY_ID_RE = re.compile(r"[0-9a-f]{16}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")

# What a person reads for each catalog.
CATALOG_WORDS = {
    "mcps": "the list of community MCPs",
    "skills": "the list of community skills",
    "agents": "the list of community agents and apps",
}
# What an admin reads: the notice's title, and the start's log line.
CATALOG_NAMES = {
    "mcps": "community MCPs",
    "skills": "community skills",
    "agents": "community agents and apps",
}


class CatalogRefused(RuntimeError):
    """A catalog list, or a folder it names, that did not pass the check."""

    def __init__(self, catalog: str, reason: str, entry: str = "") -> None:
        self.catalog = catalog
        self.reason = reason
        self.entry = entry
        super().__init__(f"{catalog}: {reason}" + (f" ({entry})" if entry else ""))

    @property
    def sentence(self) -> str:
        if self.entry:
            return f"The files of {self.entry} differ from the list OtoDock signed, so it was not installed."
        what = CATALOG_WORDS.get(self.catalog, "the community list")
        return f"{what[0].upper()}{what[1:]} did not pass OtoDock's check, so nothing is installed from it now."


class CatalogStale(RuntimeError):
    """A signed list older than the newest one this install has seen."""

    def __init__(self, catalog: str) -> None:
        self.catalog = catalog
        super().__init__(f"{catalog}: an older list")

    @property
    def sentence(self) -> str:
        what = CATALOG_WORDS.get(self.catalog, "the community list")
        return f"{what[0].upper()}{what[1:]} is being updated. Try again in a few minutes."


class CatalogUnreadable(ValueError):
    """A body that is no catalog list at all (a page a network put in its
    place): read as "could not be read", never as OtoDock's refusal."""


@dataclass(frozen=True)
class Checked:
    """What one download proved: the list that ``key_id`` signed under the
    number ``sequence``, and every folder taken from it checked against it.
    A consent given over such content records it
    (``catalog_apps.given_consent``)."""

    key_id: str
    sequence: int

    def as_dict(self) -> dict[str, Any]:
        return {"key_id": self.key_id, "sequence": self.sequence}


@dataclass
class Proved:
    """A tarball's verified list and the folders it proved, by
    ``(list_key, entry_id)``."""

    doc: dict[str, Any]
    folders: dict[tuple[str, str], Path]


# ---------------------------------------------------------------------------
# The signed bytes
# ---------------------------------------------------------------------------

def key_id_of(public_raw: bytes) -> str:
    """The key id of a raw 32-byte Ed25519 public key."""
    return hashlib.sha256(public_raw).hexdigest()[:16]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not _B64URL_RE.fullmatch(text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def check_limits(value: Any, path: str = "") -> None:
    """Raise ``ValueError`` for anything two JSON readers could read apart:
    a number that is not an integer, an integer past an IEEE double's exact
    range, a lone surrogate, a key outside the Basic Multilingual Plane."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if abs(value) > MAX_EXACT_INTEGER:
            raise ValueError(f"{path or '/'}: an integer past 2^53")
        return
    if isinstance(value, float):
        raise ValueError(f"{path or '/'}: a number that is not an integer")
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{path or '/'}: a broken character") from exc
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            check_limits(item, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path or '/'}: a key that is not text")
            check_limits(key, f"{path}/{key!r}")
            if any(ord(ch) > 0xFFFF for ch in key):
                raise ValueError(f"{path}/{key!r}: a key outside the Basic Multilingual Plane")
            check_limits(item, f"{path}/{key}")
        return
    raise ValueError(f"{path or '/'}: a value of type {type(value).__name__}")


def unsigned(doc: dict[str, Any]) -> dict[str, Any]:
    """The document without its ``signature``: what the signature covers."""
    return {k: v for k, v in doc.items() if k != "signature"}


def signed_message(catalog: str, key_id: str, doc: dict[str, Any]) -> bytes:
    """The bytes a catalog's signature covers: a fixed prefix, the catalog,
    the key id and the canonical form of the document without its
    signature."""
    if catalog not in CATALOGS:
        raise ValueError(f"unknown catalog {catalog!r}")
    if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
        raise ValueError("a key id is 16 lowercase hex")
    body = unsigned(doc)
    check_limits(body)
    return MESSAGE_PREFIX + catalog.encode() + b"\n" + key_id.encode() + b"\n" + canonical(body).encode("utf-8")


def sign_document(catalog: str, doc: dict[str, Any], private_key: Any) -> dict[str, Any]:
    """``doc`` with its ``signature`` written by ``private_key`` (an Ed25519
    private key object). The caller writes ``catalog``, ``sequence`` and the
    folder hashes first."""
    from cryptography.hazmat.primitives import serialization
    raw = private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_id = key_id_of(raw)
    body = unsigned(doc)
    signature = private_key.sign(signed_message(catalog, key_id, body))
    return {**body, "signature": {"key_id": key_id, "ed25519": b64url(signature)}}


def verify(catalog: str, doc: Any, keys: dict[str, str] | None = None) -> dict[str, Any]:
    """``doc`` when it is ``catalog``'s list, signed by a trusted key over
    ``signed_message``, with a whole ``sequence`` of 1 or more and a folder
    hash on every entry of its folder lists; else ``CatalogRefused``.
    ``keys`` defaults to ``CATALOG_KEYS``; an empty set refuses every list."""
    trusted = CATALOG_KEYS if keys is None else keys
    try:
        return _verify(catalog, doc, trusted)
    except CatalogRefused:
        raise
    except Exception as exc:  # every error inside the check is a refusal
        raise CatalogRefused(catalog, "unreadable") from exc


def _verify(catalog: str, doc: Any, trusted: dict[str, str]) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise CatalogRefused(catalog, "not-a-list")
    signature = doc.get("signature")
    if signature is None:
        raise CatalogRefused(catalog, "unsigned")
    if doc.get("catalog") != catalog:
        raise CatalogRefused(catalog, "wrong-catalog")
    sequence = doc.get("sequence")
    if type(sequence) is not int or sequence < 1:
        raise CatalogRefused(catalog, "bad-sequence")
    if (not isinstance(signature, dict) or set(signature) != {"key_id", "ed25519"}
            or not all(isinstance(v, str) for v in signature.values())):
        raise CatalogRefused(catalog, "bad-signature")
    key_id = signature["key_id"]
    public = trusted.get(key_id)
    if public is None:
        raise CatalogRefused(catalog, "unknown-key")
    for i, list_key in enumerate(FOLDER_LISTS[catalog]):
        entries = doc.get(list_key)
        if entries is None and i > 0:
            continue  # a second folder list (the agents catalog's apps) may be absent
        if not isinstance(entries, list):
            raise CatalogRefused(catalog, "no-list")
        for entry in entries:
            files = entry.get(FILES_KEY) if isinstance(entry, dict) else None
            if not isinstance(files, str) or not _HASH_RE.fullmatch(files):
                raise CatalogRefused(catalog, "no-files-hash")
    try:
        message = signed_message(catalog, key_id, doc)
    except ValueError as exc:
        raise CatalogRefused(catalog, "not-canonical") from exc
    try:
        raw_signature = _b64url_decode(signature["ed25519"])
    except (ValueError, binascii.Error) as exc:
        raise CatalogRefused(catalog, "bad-signature") from exc
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(_b64url_decode(public)).verify(raw_signature, message)
    except InvalidSignature as exc:
        raise CatalogRefused(catalog, "bad-signature") from exc
    return doc


def parse_list(raw: bytes) -> Any:
    """A list's bytes, parsed strictly: a duplicate key or ``NaN`` is a
    ``ValueError``."""
    def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"a duplicate key {key!r}")
            out[key] = value
        return out

    def _no_constant(name: str) -> Any:
        raise ValueError(f"{name} is not a number a list may hold")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constant)


def looks_like_list(catalog: str, doc: Any) -> bool:
    """Whether a raw body is a catalog list at all: an object with the
    catalog's list or a signature. Anything else (a network's page in its
    place) is "could not be read", never a refusal."""
    return isinstance(doc, dict) and (FOLDER_LISTS[catalog][0] in doc or "signature" in doc)


# ---------------------------------------------------------------------------
# The kept number
# ---------------------------------------------------------------------------

def kept_number(rows: dict[str, int], keys: Iterable[str]) -> int | None:
    """The kept number of a catalog: the highest of its rows (by key id)
    whose key is still trusted. A dropped key's numbers no longer count."""
    trusted = set(keys)
    numbers = [n for key_id, n in rows.items() if key_id in trusted]
    return max(numbers) if numbers else None


def is_older(sequence: int, kept: int | None) -> bool:
    """A verified list below the kept number is never used. An equal one is
    the same publication."""
    return kept is not None and sequence < kept


# ---------------------------------------------------------------------------
# The folders
# ---------------------------------------------------------------------------

def files_sha256(folder: Path) -> str:
    """The hash of every regular file beneath ``folder`` by its POSIX path
    below it: what an install extracts and runs. A link is never followed,
    a folder adds nothing, a file's mode is not read."""
    from services.community.community_catalog import CATALOG_MEMBER_MAX_BYTES
    from services.infra import safe_fs
    files: dict[str, str] = {}
    for step in safe_fs.walk_beneath(folder):
        for name in step.files:
            rel = f"{step.rel}/{name}" if step.rel else name
            data = safe_fs.read_bytes_beneath(folder, rel, max_size=CATALOG_MEMBER_MAX_BYTES)
            files[rel] = hashlib.sha256(data).hexdigest()
    return sha256_text(canonical({"files": files}))


def entry_folders(catalog: str, doc: dict[str, Any]) -> list[tuple[str, str]]:
    """Every ``(list_key, entry_id)`` of a list whose entries are folders:
    an MCP and a skill package by ``name``, a template and an app entry by
    ``slug``."""
    out: list[tuple[str, str]] = []
    for list_key in FOLDER_LISTS[catalog]:
        id_key = "name" if catalog in ("mcps", "skills") else "slug"
        for entry in doc.get(list_key) or []:
            if isinstance(entry, dict):
                out.append((list_key, str(entry.get(id_key) or "")))
    return out


def entry_of(doc: dict[str, Any], catalog: str, list_key: str, entry_id: str) -> dict[str, Any] | None:
    id_key = "name" if catalog in ("mcps", "skills") else "slug"
    return next((e for e in doc.get(list_key) or [] if isinstance(e, dict) and e.get(id_key) == entry_id), None)


def _registry_bytes(tarball: bytes) -> bytes | None:
    """The bytes of the ``registry.json`` at a catalog tarball's root, under
    the catalog's caps; None when it holds none."""
    from services.community import community_catalog
    from services.infra import archive_read
    with archive_read.open_tar_gz(tarball, max_unpacked=community_catalog.CATALOG_UNPACKED_MAX_BYTES) as tar:
        members = archive_read.members(tar, max_members=community_catalog.CATALOG_MAX_MEMBERS,
                                       max_member_bytes=community_catalog.CATALOG_MEMBER_MAX_BYTES)
        if not members:
            return None
        prefix = members[0].name.split("/", 1)[0]
        member = next((m for m in members if m.name == f"{prefix}/{REGISTRY_FILE}" and m.isreg()), None)
        fh = tar.extractfile(member) if member is not None else None
        return fh.read() if fh is not None else None


def registry_in_tarball(catalog: str, tarball: bytes) -> dict[str, Any]:
    """The verified list a catalog's tarball holds at its root. Inside a
    tarball every list that does not verify is a refusal, a missing one
    included."""
    try:
        raw = _registry_bytes(tarball)
        if raw is None:
            raise CatalogRefused(catalog, "no-registry")
        return verify(catalog, parse_list(raw))
    except CatalogRefused:
        raise
    except Exception as exc:  # every error inside the check is a refusal
        raise CatalogRefused(catalog, "unreadable") from exc


def unchecked_list(tarball: bytes) -> dict[str, Any] | None:
    """The list a tarball from an address of the install's own holds, read
    as it is with no check; None when it holds none that reads."""
    try:
        raw = _registry_bytes(tarball)
        doc = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def check_folder(doc: dict[str, Any], catalog: str, list_key: str, entry_id: str, folder: Path | None) -> Path:
    """``folder`` when its hash is its entry's in the verified ``doc``; else
    a refusal naming the entry."""
    entry = entry_of(doc, catalog, list_key, entry_id)
    if entry is None:
        raise CatalogRefused(catalog, "no-entry", entry_id)
    if folder is None or not folder.is_dir():
        raise CatalogRefused(catalog, "no-folder", entry_id)
    try:
        got = files_sha256(folder)
    except Exception as exc:  # every error inside the check is a refusal
        raise CatalogRefused(catalog, "files-differ", entry_id) from exc
    if got != entry.get(FILES_KEY):
        raise CatalogRefused(catalog, "files-differ", entry_id)
    return folder


def extract_entry(catalog: str, tarball: bytes, list_key: str, entry_id: str, dest: Path) -> Path | None:
    """One entry's folder out of the tarball with the extractor an install
    uses, into ``dest`` (which holds nothing else)."""
    if catalog in ("mcps", "skills"):
        from services.community.mcp_catalog_fetch import _extract_mcp_subfolder
        return _extract_mcp_subfolder(tarball, entry_id, dest)
    from services.community.community_agents_catalog import APPS_DIR, _extract_folders
    rel = entry_id if list_key == "agents" else f"{APPS_DIR}/{entry_id}"
    root = _extract_folders(tarball, [rel], into=dest, required=False)
    folder = root / rel
    return folder if folder.is_dir() else None


def proved_entry(catalog: str, doc: dict[str, Any], tarball: bytes, list_key: str, entry_id: str,
                 dest: Path) -> Path:
    """One entry's folder out of the tarball into ``dest`` by an install's
    own extractor, checked against its entry in the verified ``doc``. Any
    failure is a refusal naming the entry. A folder that fails its check is
    removed; a failed extract leaves ``dest`` to its caller."""
    if not entry_id:
        raise CatalogRefused(catalog, "no-entry")
    try:
        folder = extract_entry(catalog, tarball, list_key, entry_id, dest)
    except CatalogRefused:
        raise
    except Exception as exc:  # an extract that fails is a refusal
        raise CatalogRefused(catalog, "no-folder", entry_id) from exc
    try:
        return check_folder(doc, catalog, list_key, entry_id, folder)
    except CatalogRefused:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        raise


def prove(catalog: str, tarball: bytes, names: list[tuple[str, str]] | None, dest: Path) -> Proved:
    """What a tarball proves: its own list, verified before any member is
    read, and each named entry's folder (all of them when ``names`` is None),
    each extracted into a fresh folder under ``dest`` by an install's own
    extractor and checked against its entry. Any failure is a refusal."""
    doc = registry_in_tarball(catalog, tarball)
    wanted = entry_folders(catalog, doc) if names is None else list(names)
    folders: dict[tuple[str, str], Path] = {}
    for list_key, entry_id in wanted:
        if not entry_id:
            raise CatalogRefused(catalog, "no-entry")
        sub = Path(tempfile.mkdtemp(prefix=f"{list_key}-", dir=dest))
        try:
            folders[(list_key, entry_id)] = proved_entry(catalog, doc, tarball, list_key, entry_id, sub)
        except CatalogRefused:
            shutil.rmtree(sub, ignore_errors=True)
            raise
    return Proved(doc=doc, folders=folders)


# ---------------------------------------------------------------------------
# The platform's fetches: OtoDock's addresses, the kept number, refusals
# ---------------------------------------------------------------------------

def is_otodock_address(catalog: str, url: str) -> bool:
    """Whether ``url`` is an address of OtoDock's catalog repositories on
    GitHub: one of GitHub's hosts, and ``OtoDock/community-<catalog>`` as
    the path's first two segments (the two after ``repos/`` on the API),
    compared segment by segment without case, whatever the ref and form.
    An address that cannot be read is OtoDock's, so its check stays on."""
    import httpx
    try:
        parsed = httpx.URL(url)
        host = parsed.host.lower()
        segments = [s.lower() for s in parsed.path.split("/") if s]
    except Exception:  # noqa: BLE001  # an address no reader can take is checked
        return True
    if host not in GITHUB_HOSTS:
        return False
    if host == "api.github.com":
        if not segments or segments[0] != "repos":
            return False
        segments = segments[1:]
    return len(segments) >= 2 and segments[0] == "otodock" and segments[1] in OTODOCK_REPOSITORIES


def checked_addresses() -> dict[str, list[str]]:
    """The addresses each catalog's check reads in this process: its raw
    list and its tarball (both of the agents catalog's)."""
    from services.community import (
        community_agents_catalog as agents,
        community_catalog,
        mcp_catalog_fetch,
        skills_installer,
    )
    return {
        "mcps": [community_catalog.REGISTRY_RAW_URL, mcp_catalog_fetch.CATALOG_TARBALL_URL],
        "skills": [community_catalog.SKILLS_REGISTRY_RAW_URL, skills_installer.SKILLS_TARBALL_URL],
        "agents": [agents.REGISTRY_RAW_URL, agents.TARBALL_URL, agents.TARBALL_FALLBACK_URL],
    }


def own_addresses(catalog: str, part: str) -> list[str]:
    """The addresses of ``catalog``'s ``part`` (``list``: its raw list;
    ``downloads``: its tarball's addresses) that are the install's own."""
    urls = checked_addresses()[catalog]
    return [u for u in (urls[:1] if part == "list" else urls[1:]) if not is_otodock_address(catalog, u)]


def downloads_checked(catalog: str) -> bool:
    """Whether every address ``catalog``'s downloads may come from is
    OtoDock's, so whichever answers is checked: what a dialog that has
    fetched nothing yet may promise."""
    return not own_addresses(catalog, "downloads")


def checked_by(doc: dict[str, Any] | None) -> Checked | None:
    """The verdict of a list ``snapshot`` verified; None for an address of
    the install's own."""
    if doc is None:
        return None
    return Checked(key_id=str(doc["signature"]["key_id"]), sequence=int(doc["sequence"]))


def still_trusted(key_id: str | None) -> bool:
    """Whether ``key_id`` is a key this release trusts: a verdict recorded
    under a key a later release dropped proves nothing more."""
    return bool(key_id) and key_id in CATALOG_KEYS


def log_own_addresses() -> list[str]:
    """At the start, one log line for each catalog's list and each
    catalog's downloads that this install reads from an address of its own,
    naming every such host; answers the lines."""
    from urllib.parse import urlsplit
    lines = []
    for catalog in checked_addresses():
        for part in ("list", "downloads"):
            hosts = list(dict.fromkeys(urlsplit(u).hostname or u for u in own_addresses(catalog, part)))
            if not hosts:
                continue
            if part == "list":
                lines.append(f"The list of {CATALOG_NAMES[catalog]} comes from {', '.join(hosts)}, this "
                             "install's own address: OtoDock does not check it.")
            else:
                lines.append(f"The downloads of {CATALOG_NAMES[catalog]} come from {', '.join(hosts)}, this "
                             "install's own address: OtoDock does not check them.")
    for line in lines:
        logger.info("%s", line)
    return lines


def _known_address(catalog: str, url: str, part: str) -> None:
    """Refuse an address that is not the one this install reads
    ``catalog``'s ``part`` from (``list``: its raw list; ``downloads``: its
    tarball's addresses): a caller's wrong address is never read as the
    install's own."""
    addresses = checked_addresses().get(catalog, [])
    if url not in (addresses[:1] if part == "list" else addresses[1:]):
        logger.error("The %s were asked for at an address this install does not read their %s from: refused",
                     CATALOG_NAMES.get(catalog, catalog), part)
        raise CatalogRefused(catalog, "unknown-address")


def older_list(exc: BaseException | None) -> bool:
    """Whether ``exc`` comes from a list older than the one this install
    keeps, an HTTP answer raised from one included. Only the cause an error
    names counts: another error raised while one is handled is no older
    list."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CatalogStale):
            return True
        seen.add(id(exc))
        exc = exc.__cause__
    return False


def sequence_key(catalog: str, key_id: str) -> str:
    return f"{SEQUENCE_KEY_PREFIX}{catalog}_{key_id}"


def _kept_rows(catalog: str) -> dict[str, int]:
    """This install's kept number of ``catalog`` by trusted key id."""
    from storage import database as db
    keys = {sequence_key(catalog, key_id): key_id for key_id in CATALOG_KEYS}
    return {keys[k]: n for k, n in db.read_setting_ints(list(keys)).items()}


async def _keep(catalog: str, doc: dict[str, Any]) -> None:
    """Hold a verified list to the kept number: an older one is
    ``CatalogStale``; a newer one raises its key's row. A number that cannot
    be read keeps the list out."""
    from storage import database as db
    key_id, sequence = doc["signature"]["key_id"], doc["sequence"]
    try:
        rows = await asyncio.to_thread(_kept_rows, catalog)
    except Exception as exc:
        logger.warning("The kept number of the %s could not be read: %s", CATALOG_NAMES[catalog], exc)
        raise CatalogStale(catalog) from exc
    if is_older(sequence, kept_number(rows, CATALOG_KEYS)):
        raise CatalogStale(catalog)
    if rows.get(key_id, 0) < sequence:
        try:
            await asyncio.to_thread(db.raise_setting_int, sequence_key(catalog, key_id), sequence)
        except Exception as exc:  # noqa: BLE001  # the list passed; its number is kept at the next read
            logger.warning("The kept number of the %s was not raised: %s", CATALOG_NAMES[catalog], exc)


def notice_line(exc: CatalogRefused) -> str:
    """The admins' line for a refusal: the package for a folder, the
    catalog for a list."""
    if exc.entry:
        return exc.sentence
    what = CATALOG_WORDS.get(exc.catalog, "the community list")
    return (f"OtoDock could not confirm that {what} comes from OtoDock. Nothing is installed or updated from "
            "it until a list that passes arrives. Everything already installed keeps working. If a newer "
            "OtoDock is out, update it first. If this lasts more than a day, write to security@otodock.io.")


def notice_title(exc: CatalogRefused) -> str:
    if exc.entry:
        return "A community package did not pass the check"
    return f"The {CATALOG_NAMES.get(exc.catalog, 'community list')} did not pass the check"


def refused(exc: CatalogRefused) -> None:
    """Record a refusal: a log line now, and one notice to the admins per
    catalog (or package) and kept number, sent apart from the caller, which
    may hold a catalog's lock. Called off the event loop it logs and sends
    no notice: the refusal stands either way."""
    from core import background
    logger.warning("The %s did not pass the check: %s%s", CATALOG_NAMES.get(exc.catalog, exc.catalog),
                   exc.reason, f" ({exc.entry})" if exc.entry else "")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("The notice of a refused catalog list was not sent: no event loop runs here")
        return
    background.spawn(_tell(exc), name="refusal-notice", owner="catalog_trust")


async def _tell(exc: CatalogRefused) -> None:
    """The refusal's notice. A notice that fails is logged and changes
    nothing."""
    try:
        from services.notifications import notification_manager
        kept = kept_number(await asyncio.to_thread(_kept_rows, exc.catalog), CATALOG_KEYS)
        slot = f"{exc.catalog}:{exc.entry}" if exc.entry else exc.catalog
        await notification_manager.tell_admins_once(
            mark=TOLD_MARK, items=[(slot, f"refused at {kept if kept is not None else 'none'}", notice_line(exc))],
            title=notice_title(exc), source="community_catalog", source_id="catalog-refused", severity="warning")
    except Exception:  # the refusal stands whatever the notice does
        logger.exception("The notice of a refused catalog list was not sent")


def read_raw(catalog: str, raw: bytes) -> dict[str, Any]:
    """A raw list from OtoDock's address, parsed strictly. A body that is no
    catalog list (a page a network put in its place) is
    ``CatalogUnreadable``; a list that only a lenient parse reads is
    refused."""
    try:
        doc = parse_list(raw)
    except ValueError:
        try:
            lenient = json.loads(raw)
        except ValueError as exc:
            raise CatalogUnreadable(f"{catalog}: the body is not JSON") from exc
        if looks_like_list(catalog, lenient):
            raise CatalogRefused(catalog, "not-canonical") from None
        raise CatalogUnreadable(f"{catalog}: the body is no catalog list") from None
    if not looks_like_list(catalog, doc):
        raise CatalogUnreadable(f"{catalog}: the body is no catalog list")
    return doc


async def accepted(catalog: str, url: str, raw: bytes) -> Any:
    """The raw list at ``url`` this install may use. An address of the
    install's own answers its body as read. OtoDock's is read strictly,
    verified and held to the kept number: a refusal is recorded and told
    (``CatalogRefused``), an older list is ``CatalogStale``, a body that is
    no list ``CatalogUnreadable``. An address that is not the one this
    install reads the catalog's list from is refused."""
    _known_address(catalog, url, "list")
    if not is_otodock_address(catalog, url):
        return json.loads(raw)
    try:
        doc = verify(catalog, read_raw(catalog, raw))
    except CatalogRefused as exc:
        refused(exc)
        raise
    await _keep(catalog, doc)
    return doc


async def snapshot(catalog: str, url: str, tarball: bytes) -> dict[str, Any] | None:
    """The verified list inside the tarball from ``url``, held to the kept
    number, read before any member is parsed or written; None for an
    address of the install's own. A refusal is recorded and told. An
    address that is not one this install downloads the catalog from is
    refused."""
    _known_address(catalog, url, "downloads")
    if not is_otodock_address(catalog, url):
        return None
    try:
        doc = await asyncio.to_thread(registry_in_tarball, catalog, tarball)
    except CatalogRefused as exc:
        refused(exc)
        raise
    await _keep(catalog, doc)
    return doc


async def checked_entry_folder(catalog: str, doc: dict[str, Any], tarball: bytes, list_key: str,
                               entry_id: str, dest: Path) -> Path:
    """``proved_entry`` for the platform's fetches: a refused folder is
    recorded and told, then refused."""
    try:
        return await asyncio.to_thread(proved_entry, catalog, doc, tarball, list_key, entry_id, dest)
    except CatalogRefused as exc:
        refused(exc)
        raise


def refusal_http(exc: CatalogRefused | CatalogStale) -> Any:
    """The HTTP answer of a refusal or an older list on a download's road,
    as every download failure there already is."""
    from fastapi import HTTPException
    return HTTPException(502, exc.sentence)
