"""Community-agents catalog fetcher.

Mirrors ``services/community/community_catalog.py`` (which serves the MCPs catalog)
but points at ``OtoDock/community-agents``. Same caching strategy: 60s
in-process TTL, ETag-aware revalidation, stale fallback on GitHub outage.

Entry points used by ``api/mcp/community.py`` and
``services/community/community_agent_installer.py``:

- :func:`fetch_registry` — parsed ``registry.json`` (cached).
- :func:`fetch_manifest` — one template's ``agent.json`` (cached).
- :func:`fetch_readme` — one template's ``README.md`` (cached).
- :func:`fetch_and_extract_template` — downloads the repo tarball, extracts
  the ``<slug>/`` subfolder into a tempdir, returns the path. Caller is
  responsible for cleaning it up. :func:`fetch_and_extract_entry` does the
  same for an app entry (``apps/<slug>/``).
- :func:`augment_entry` — adds local platform state (``installed_as``,
  ``platform_compat_ok``).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx

from services.community import catalog_trust, community_catalog
from services.infra import archive_read
from services.infra.path_confinement import (
    PathOutsideRoot,
    normalize_rel_path,
    resolve_under,
)
from services.mcp import mcp_manifest_types

logger = logging.getLogger("otodock.community-agents-catalog")


# Env-overridable for DEV/TEST only (staging catalog / local static server).
import os as _os

REGISTRY_RAW_URL = _os.environ.get("OTODOCK_AGENTS_CATALOG_REGISTRY_URL") or (
    "https://raw.githubusercontent.com/OtoDock/community-agents/main/registry.json"
)
TEMPLATE_RAW_BASE = _os.environ.get("OTODOCK_AGENTS_CATALOG_RAW_BASE") or (
    "https://raw.githubusercontent.com/OtoDock/community-agents/main"
)
TARBALL_URL = _os.environ.get("OTODOCK_AGENTS_CATALOG_TARBALL_URL") or (
    "https://codeload.github.com/OtoDock/community-agents/tar.gz/main"
)
TARBALL_FALLBACK_URL = _os.environ.get("OTODOCK_AGENTS_CATALOG_TARBALL_FALLBACK_URL") or (
    "https://github.com/OtoDock/community-agents/tarball/main"
)

REGISTRY_CACHE_TTL_SECONDS = 60
MANIFEST_CACHE_TTL_SECONDS = 300
README_CACHE_TTL_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 10.0
TARBALL_TIMEOUT_SECONDS = 30.0


@dataclass
class _CacheEntry:
    value: Any
    fetched_at: float = 0.0
    etag: str | None = None


_registry_cache: _CacheEntry = _CacheEntry(value=None)
_manifest_cache: dict[str, _CacheEntry] = {}
_readme_cache: dict[str, _CacheEntry] = {}
_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# Fetch helpers (mirror services/community/community_catalog.py)
# ---------------------------------------------------------------------------

async def _http_get_json(url: str, etag: str | None) -> tuple[Any | None, str | None, int]:
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    async with community_catalog.http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.json(), resp.headers.get("etag"), resp.status_code


async def _http_get_body(url: str, etag: str | None) -> tuple[bytes | None, str | None, int]:
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    async with community_catalog.http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.content, resp.headers.get("etag"), resp.status_code


async def _http_get_text(url: str, etag: str | None) -> tuple[str | None, str | None, int]:
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    async with community_catalog.http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.text, resp.headers.get("etag"), resp.status_code


async def fetch_registry() -> dict[str, Any]:
    """Return the parsed agents registry.json (cached + stale-fallback). The
    cache holds only a list that passed ``catalog_trust.accepted``: a
    refused one drops the cached copy and its ETag and raises
    ``CatalogRefused``; an older one serves the cached copy, else raises
    ``CatalogStale``."""
    now = time.monotonic()
    cached = _registry_cache.value
    if cached is not None and now - _registry_cache.fetched_at < REGISTRY_CACHE_TTL_SECONDS:
        return cached

    async with _lock:
        now = time.monotonic()
        if _registry_cache.value is not None and now - _registry_cache.fetched_at < REGISTRY_CACHE_TTL_SECONDS:
            return _registry_cache.value
        try:
            raw, etag, status = await _http_get_body(
                REGISTRY_RAW_URL, _registry_cache.etag,
            )
            if status == 304 and _registry_cache.value is not None:
                _registry_cache.fetched_at = now
                return _registry_cache.value
            if raw is None:
                raise RuntimeError("agents registry GET returned no body and no cache")
            body = await catalog_trust.accepted("agents", REGISTRY_RAW_URL, raw)
            _registry_cache.value = body
            _registry_cache.fetched_at = now
            _registry_cache.etag = etag
            return body
        except catalog_trust.CatalogRefused:
            _registry_cache.value, _registry_cache.etag, _registry_cache.fetched_at = None, None, 0.0
            raise
        except catalog_trust.CatalogStale:
            if _registry_cache.value is not None:
                _registry_cache.fetched_at = now
                return _registry_cache.value
            raise
        except Exception as exc:
            if _registry_cache.value is not None:
                logger.warning(
                    "Failed to refresh agents registry (%s) — serving stale cache",
                    exc,
                )
                return _registry_cache.value
            logger.error("Failed to load agents registry: %s", exc)
            raise


async def fetch_manifest(template_slug: str) -> dict[str, Any]:
    """Return one template's parsed ``agent.json``."""
    url = f"{TEMPLATE_RAW_BASE}/{template_slug}/agent.json"
    cached = _manifest_cache.get(template_slug)
    now = time.monotonic()
    if cached and cached.value and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
        return cached.value
    async with _lock:
        cached = _manifest_cache.get(template_slug)
        now = time.monotonic()
        if cached and cached.value and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
            return cached.value
        body, etag, status = await _http_get_json(url, cached.etag if cached else None)
        if status == 304 and cached and cached.value is not None:
            cached.fetched_at = now
            return cached.value
        entry = _CacheEntry(value=body, fetched_at=now, etag=etag)
        _manifest_cache[template_slug] = entry
        # A 304 was answered from the cache above: this is the fetched document.
        return cast("dict[str, Any]", body)


async def fetch_readme(template_slug: str) -> str:
    """Return one template's markdown README."""
    url = f"{TEMPLATE_RAW_BASE}/{template_slug}/README.md"
    cached = _readme_cache.get(template_slug)
    now = time.monotonic()
    if cached and cached.value and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
        return cached.value
    async with _lock:
        cached = _readme_cache.get(template_slug)
        now = time.monotonic()
        if cached and cached.value and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
            return cached.value
        body, etag, status = await _http_get_text(url, cached.etag if cached else None)
        if status == 304 and cached and cached.value:
            cached.fetched_at = now
            return cached.value
        entry = _CacheEntry(value=body, fetched_at=now, etag=etag)
        _readme_cache[template_slug] = entry
        return body or ""


_PICTURE_CACHE_TTL_SECONDS = 3600
_PICTURE_MAX_BYTES = 512 * 1024
# At most this many pictures are held; the oldest goes first.
_PICTURE_CACHE_MAX = 256
_picture_cache: dict[str, _CacheEntry] = {}
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# Where the catalog keeps the pictures of a template's apps and of an entry.
APPS_DIR = "apps"


def picture_path(template_slug: str, app_slug: str) -> str | None:
    """The catalog path of an app's picture: a template's app's
    (``<template>/pictures/<app>.png``) or an entry's (``apps/<entry>/picture.png``,
    ``template_slug`` empty). None for a name that is not a plain slug."""
    if not _is_safe_name(app_slug) or "/" in app_slug:
        return None
    if not template_slug:
        return f"{APPS_DIR}/{app_slug}/picture.png"
    if not _is_safe_name(template_slug) or "/" in template_slug:
        return None
    return f"{template_slug}/pictures/{app_slug}.png"


async def fetch_picture(template_slug: str, app_slug: str) -> bytes | None:
    """An app's picture (``picture_path``), a PNG of at most 512 KB, cached
    an hour, at most ``_PICTURE_CACHE_MAX`` held; None when the catalog has
    none."""
    key = picture_path(template_slug, app_slug)
    return await fetch_png(key) if key is not None else None


def entry_icon_path(entry: str) -> str | None:
    """The catalog path of an app entry's icon (``apps/<entry>/icon.png``,
    beside its picture, outside the signed tree)."""
    if not _is_safe_name(entry) or "/" in entry:
        return None
    return f"{APPS_DIR}/{entry}/icon.png"


async def fetch_png(key: str) -> bytes | None:
    """A PNG of the catalog at ``key``, at most 512 KB, cached an hour, at
    most ``_PICTURE_CACHE_MAX`` held; None when the catalog has none."""
    now = time.monotonic()
    cached = _picture_cache.get(key)
    if cached and now - cached.fetched_at < _PICTURE_CACHE_TTL_SECONDS:
        return cached.value or None
    url = f"{TEMPLATE_RAW_BASE}/{key}"
    body: bytes | None = None
    try:
        async with community_catalog.http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(url)
        if resp.status_code == 200 and resp.content.startswith(_PNG_MAGIC) and len(resp.content) <= _PICTURE_MAX_BYTES:
            body = resp.content
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.debug("picture fetch failed for %s: %s", key, exc)
    _picture_cache.pop(key, None)
    while len(_picture_cache) >= _PICTURE_CACHE_MAX:
        _picture_cache.pop(next(iter(_picture_cache)))
    _picture_cache[key] = _CacheEntry(value=body, fetched_at=now, etag=None)
    return body


# ---------------------------------------------------------------------------
# Tarball fetch + extract
# ---------------------------------------------------------------------------

async def fetch_and_extract_template(template_slug: str) -> tuple[Path, catalog_trust.Checked | None]:
    """Download the community-agents tarball, extract the ``<slug>/``
    subfolder into a fresh tempdir, and return the path. The caller removes
    its parent. The entries the template's ``apps.json`` names come out of
    the same tarball into ``apps/<name>/`` beside it (``entries_beside``);
    one the tarball lacks is left for the loader to refuse.

    From OtoDock's catalog every folder is checked against the verified list
    inside the same tarball, the template before its ``apps.json`` is read;
    a named entry the list lacks is left out like one the tarball lacks.

    Answers the template's folder and the check's verdict
    (``catalog_trust.checked_by``): set only when every folder that came
    out was proven against OtoDock's list, None for an address of the
    install's own.

    Path-traversal safe: every extracted entry's resolved absolute path is
    checked to remain inside the tempdir.
    """
    from services.community.community_agent_template_store import named_entry_names
    if not _is_safe_name(template_slug):
        raise ValueError(f"Unsafe catalog folders: {[template_slug]!r}")
    try:
        tarball, doc = await _fetch_tarball()
        root = Path(tempfile.mkdtemp(prefix="community-agents-"))
        try:
            if doc is None:
                await asyncio.to_thread(_extract_folders, tarball, [template_slug], into=root)
                names = named_entry_names(root / template_slug)
                if names:
                    await asyncio.to_thread(_extract_folders, tarball, [f"{APPS_DIR}/{n}" for n in names],
                                            into=root, required=False)
            else:
                if catalog_trust.entry_of(doc, "agents", "agents", template_slug) is None:
                    raise FileNotFoundError(f"'{template_slug}' not found in community-agents tarball")
                await _checked(doc, tarball, "agents", template_slug, root)
                for name in named_entry_names(root / template_slug):
                    if catalog_trust.entry_of(doc, "agents", APPS_DIR, name) is not None:
                        await _checked(doc, tarball, APPS_DIR, name, root)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
    except archive_read.ArchiveTooLarge as exc:
        from fastapi import HTTPException
        raise HTTPException(502, f"The community agents could not be read. {exc}") from exc
    return root / template_slug, catalog_trust.checked_by(doc)


def entries_beside(template_dir: Path) -> Path:
    """Where ``fetch_and_extract_template`` put the template's named entries."""
    return template_dir.parent / APPS_DIR


async def fetch_template(template_slug: str) -> tuple[Any, Path]:
    """The catalog's template ``template_slug``, fetched, extracted and
    loaded with its named entries, and the folder that holds it, which the
    caller removes. The template carries the check's verdict
    (``template.checked``). A template that does not load raises (its
    ``TemplateValidationError``) with the folder already removed."""
    from services.community.community_agent_template_store import load_template_from_dir
    extracted, checked = await fetch_and_extract_template(template_slug)
    try:
        template = await asyncio.to_thread(
            lambda: load_template_from_dir(extracted, entries=entries_beside(extracted)))
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, extracted.parent, True)
        raise
    template.checked = checked
    return template, extracted.parent


async def fetch_entries_into(names: list[str], dest: Path) -> Path:
    """The named app entries out of the catalog's tarball into ``dest``
    (``apps/<name>/`` there, one the tarball lacks left out), for a template
    that did not come from the catalog: answers the folder the loader reads
    the entries from. Each entry comes out into a fresh folder, is checked
    there against the verified list when the catalog is OtoDock's (a name
    the list lacks is left out), and then takes the place of whatever sits
    at its name in ``dest``: a file already there never sits beside it."""
    if not names or not all(_is_safe_name(n) and "/" not in n for n in names):
        raise ValueError(f"Unsafe app entries: {names!r}")
    try:
        tarball, doc = await _fetch_tarball()
        fresh = Path(tempfile.mkdtemp(prefix="community-entries-"))
        try:
            if doc is None:
                await asyncio.to_thread(_extract_folders, tarball, [f"{APPS_DIR}/{n}" for n in names],
                                        into=fresh, required=False)
            else:
                for name in names:
                    if catalog_trust.entry_of(doc, "agents", APPS_DIR, name) is not None:
                        await _checked(doc, tarball, APPS_DIR, name, fresh)
            await asyncio.to_thread(_move_entries, fresh, dest)
        finally:
            await asyncio.to_thread(shutil.rmtree, fresh, True)
    except archive_read.ArchiveTooLarge as exc:
        from fastapi import HTTPException
        raise HTTPException(502, f"The community agents could not be read. {exc}") from exc
    return dest / APPS_DIR


def _move_entries(fresh: Path, dest: Path) -> None:
    """Each entry folder of ``fresh/apps`` into ``dest/apps``, in place of
    whatever sits at its name there. Reached with no link followed: a link
    at ``dest`` or below it is refused."""
    from services.infra import safe_fs
    src = fresh / APPS_DIR
    if not src.is_dir():
        return
    root, base = dest.parent, dest.name
    safe_fs.mkdirs_beneath(root, f"{base}/{APPS_DIR}")
    for entry in sorted(p.name for p in src.iterdir()):
        rel = f"{base}/{APPS_DIR}/{entry}"
        kind = safe_fs.kind_beneath(root, rel).kind
        if kind == "dir":
            safe_fs.rmtree_beneath(root, rel)
        elif kind != "missing":
            safe_fs.unlink_beneath(root, rel)
        safe_fs.move_beneath(fresh, f"{APPS_DIR}/{entry}", rel, dst_root=root)


async def fetch_and_extract_entry(entry_slug: str) -> tuple[Path, catalog_trust.Checked | None]:
    """The same for one app entry (``apps/<slug>/``): the entry's folder and
    the check's verdict. The caller removes ``folder.parents[1]``."""
    if not _is_safe_name(entry_slug) or "/" in entry_slug:
        raise ValueError(f"Unsafe app entry: {entry_slug!r}")
    rel = f"{APPS_DIR}/{entry_slug}"
    try:
        tarball, doc = await _fetch_tarball()
        if doc is None:
            root = await asyncio.to_thread(_extract_folders, tarball, [rel])
        else:
            if catalog_trust.entry_of(doc, "agents", APPS_DIR, entry_slug) is None:
                raise FileNotFoundError(f"'{rel}' not found in community-agents tarball")
            root = Path(tempfile.mkdtemp(prefix="community-agents-"))
            try:
                await _checked(doc, tarball, APPS_DIR, entry_slug, root)
            except BaseException:
                shutil.rmtree(root, ignore_errors=True)
                raise
    except archive_read.ArchiveTooLarge as exc:
        from fastapi import HTTPException
        raise HTTPException(502, f"The community agents could not be read. {exc}") from exc
    return root / rel, catalog_trust.checked_by(doc)


async def _checked(doc: dict[str, Any], tarball: bytes, list_key: str, entry_id: str, dest: Path) -> Path:
    """One entry's folder into ``dest``, checked against the verified list;
    a refusal is the 502 of its sentence."""
    try:
        return await catalog_trust.checked_entry_folder("agents", doc, tarball, list_key, entry_id, dest)
    except catalog_trust.CatalogRefused as exc:
        raise catalog_trust.refusal_http(exc) from exc


async def _fetch_tarball() -> tuple[bytes, dict[str, Any] | None]:
    """Fetch the repo tarball and its snapshot: the verified list inside it
    when the address that answered is OtoDock's, None for an address of the
    install's own. Tries codeload first (CDN), then archive fallback. Both
    follow redirects automatically. A body past the catalog's cap is
    ``archive_read.ArchiveTooLarge`` and is not tried again; a list that did
    not pass, or an older one, is the 502 of its sentence."""
    async with community_catalog.http_client(
        timeout=TARBALL_TIMEOUT_SECONDS, follow_redirects=True,
    ) as client:
        try:
            url = TARBALL_URL
            tarball = await community_catalog.get_archive(client, url)
        except httpx.HTTPError:
            logger.warning("codeload fetch failed; trying archive URL")
            url = TARBALL_FALLBACK_URL
            tarball = await community_catalog.get_archive(client, url)
    try:
        return tarball, await catalog_trust.snapshot("agents", url, tarball)
    except (catalog_trust.CatalogRefused, catalog_trust.CatalogStale) as exc:
        raise catalog_trust.refusal_http(exc) from exc


def _is_safe_name(name: str) -> bool:
    """A clean relative name, unchanged by ``normalize_rel_path``: no leading
    or trailing slash, no empty, ``.`` or ``..`` segment, no NUL."""
    try:
        return bool(name) and normalize_rel_path(name) == name
    except PathOutsideRoot:
        return False


def _extract_folders(tarball: bytes, rels: list[str], *, into: Path | None = None,
                     required: bool = True) -> Path:
    """Extract the catalog folders ``rels`` (a template's ``<slug>``, an
    entry's ``apps/<slug>``) of OtoDock-community-agents-<sha>/ into a fresh
    temp dir, or ``into``, and return it; each must be in the tarball unless
    ``required`` is off.
    """
    if not rels or not all(_is_safe_name(r) for r in rels):
        raise ValueError(f"Unsafe catalog folders: {rels!r}")
    prefixes = tuple(f"{r}/" for r in rels)
    with archive_read.open_tar_gz(tarball, max_unpacked=community_catalog.CATALOG_UNPACKED_MAX_BYTES) as tar:
        # The whole listing under the catalog's caps before the folder is made.
        listed = archive_read.members(tar, max_members=community_catalog.CATALOG_MAX_MEMBERS,
                                      max_member_bytes=community_catalog.CATALOG_MEMBER_MAX_BYTES)
        tempdir = into if into is not None else Path(tempfile.mkdtemp(prefix="community-agents-"))
        root_prefix: str | None = None
        for member in listed:
            # The repo tarball wraps everything in a top-level dir like
            # "OtoDock-community-agents-9c62e60/". Strip it.
            parts = member.name.split("/", 1)
            if root_prefix is None and parts and parts[0]:
                root_prefix = parts[0] + "/"
            if not root_prefix or not member.name.startswith(root_prefix):
                continue
            rel = member.name[len(root_prefix):]
            if not rel or not rel.startswith(prefixes):
                continue
            if not _is_safe_name(rel):
                logger.warning("skipping unsafe tar entry %r", member.name)
                continue
            dest = tempdir / rel
            try:
                resolve_under(dest, tempdir)
            except PathOutsideRoot:
                logger.warning("path-traversal blocked %r", member.name)
                continue
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isreg():
                # A link resolves against the archive (a missing target is
                # a KeyError, a 500); a template is regular files only.
                logger.warning("skipping non-file tar entry %r", member.name)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            f = tar.extractfile(member)
            if f is None:
                continue
            dest.write_bytes(f.read())
    missing = [r for r in rels if not (tempdir / r).is_dir()]
    if missing and required:
        # Clean up before raising.
        import shutil
        shutil.rmtree(tempdir, ignore_errors=True)
        raise FileNotFoundError(
            f"'{missing[0]}' not found in community-agents tarball",
        )
    return tempdir


# ---------------------------------------------------------------------------
# What an install needs (the dialogs' preview)
# ---------------------------------------------------------------------------

def _mcp_label(name: str, manifest: Any, catalog_entry: dict[str, Any] | None) -> str:
    """The name a person reads for an MCP: the installed one's, else the
    community catalog's, else its id."""
    return (manifest.label if manifest else (catalog_entry or {}).get("label")) or name


async def mcp_labels(names: list[str]) -> dict[str, str]:
    """The name a person reads for each MCP a template lists, for the store's
    cards and the notices (``_mcp_label``, the install preview's own). The
    catalog is read only for an MCP that is not installed."""
    from services.community import community_catalog
    from services.mcp import mcp_registry
    manifests = {n: mcp_registry.get_manifest(n) for n in names}
    catalog: dict = {}
    if any(m is None for m in manifests.values()):
        try:
            catalog = {m.get("name"): m for m in (await community_catalog.fetch_registry()).get("mcps", [])}
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
            logger.debug("Community registry lookup for MCP labels failed: %s", exc)
    return {n: _mcp_label(n, manifests[n], catalog.get(n)) for n in names}


async def mcp_plan(entry: dict[str, Any], proposed_slug: str, is_admin: bool) -> list[dict[str, Any]]:
    """Every MCP a template requires, classified for the install dialog:
    ready, to be requested, or blocked (installed nowhere, in no catalog,
    or explicit with no instance). Each row names the MCP as a person reads
    it (``label``) and says whether every agent has it (``core``). A row from
    the community catalog needs a request unless the installer is an admin,
    whose install adds the MCP itself."""
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store
    core = set(await asyncio.to_thread(mcp_registry.core_mcp_names))
    required = [raw["name"] for raw in entry.get("required_mcps") or [] if isinstance(raw, dict) and raw.get("name")]
    manifests = {name: await asyncio.to_thread(mcp_registry.get_manifest, name) for name in required}
    catalog: dict[str, Any] = {}
    not_used = ""  # the sentence of a list that did not pass the check, or an older one
    if any(m is None for m in manifests.values()):
        try:
            catalog = {m.get("name"): m for m in (await community_catalog.fetch_registry()).get("mcps", [])}
        except (catalog_trust.CatalogRefused, catalog_trust.CatalogStale) as refusal:
            not_used = refusal.sentence
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
            logger.debug("Community registry lookup for the template's MCPs failed: %s", exc)
    out: list[dict[str, Any]] = []
    for name in required:
        local_manifest, catalog_entry = manifests[name], catalog.get(name)
        named = {"name": name, "core": name in core, "label": _mcp_label(name, local_manifest, catalog_entry)}
        if local_manifest is None:
            reason = not_used or (
                "Not installed" + ("; in community catalog" if catalog_entry else "; NOT in any catalog"))
            out.append({
                **named, "installed": False,
                "request_type": "install" if catalog_entry else None,
                "blocked": catalog_entry is None, "needs_request": catalog_entry is None or not is_admin,
                "reason": reason,
                # The dialog shows this sentence: the other reasons are no person's words.
                "catalog_refused": not_used or None,
            })
            continue
        assignment = getattr(local_manifest, "assignment_mode", mcp_manifest_types.ASSIGNMENT_AUTO)
        if assignment != mcp_manifest_types.ASSIGNMENT_EXPLICIT:
            out.append({**named, "installed": True, "request_type": None, "blocked": False,
                        "needs_request": False, "reason": "Ready for every agent."})
            continue
        instances = await asyncio.to_thread(mcp_store.get_mcp_instances, name)
        if any(i.get("assigned_to_all") for i in instances) or any(
                proposed_slug in (i.get("agents") or []) for i in instances):
            out.append({**named, "installed": True, "request_type": None, "blocked": False,
                        "needs_request": False, "reason": "Ready: an instance allows this agent."})
        elif instances:
            out.append({**named, "installed": True, "request_type": "access", "blocked": False,
                        "needs_request": not is_admin, "reason": "The agent will be attached to an instance."})
        else:
            out.append({**named, "installed": True, "request_type": "access", "blocked": True,
                        "needs_request": True,
                        "reason": "No instance is set up yet. An admin must create one first."})
    return out


# ---------------------------------------------------------------------------
# Augmentation (local-state overlay)
# ---------------------------------------------------------------------------

def augment_entry(
    entry: dict[str, Any],
    installed_as: dict[str, list[str]],
) -> dict[str, Any]:
    """Add ``installed_as`` (list of agent slugs on this platform installed
    from this template) to a registry entry.

    ``installed_as`` is the inverse of the agent's ``community_template``
    column — built from a single SQL query in the API layer.
    """
    from services.community import community_catalog
    name = entry.get("slug") or entry.get("name")
    return {
        **entry,
        "installed_as": sorted(installed_as.get(name, [])),  # type: ignore[arg-type]  # typeshed types dict.get's key as the key type; an entry with no slug or name looks up None and gets the default
        "platform_compat_ok": community_catalog.platform_version_ok(
            entry.get("platform_min_version"),
        ),
    }


async def collect_local_state() -> dict[str, list[str]]:
    """Return ``{template_slug: [agent_slug, ...]}`` of every agent installed
    from a community-agents template.
    """
    from storage.pg import get_conn

    def _q():
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT slug, community_template FROM agents "
                "WHERE community_template IS NOT NULL"
            ).fetchall()
            out: dict[str, list[str]] = {}
            for r in rows:
                out.setdefault(r["community_template"], []).append(r["slug"])
            return out

    return await asyncio.to_thread(_q)
