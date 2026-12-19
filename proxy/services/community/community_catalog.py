"""Community MCP catalog fetcher.

Reads the OtoDock community MCP catalog from
``https://raw.githubusercontent.com/OtoDock/community-mcps/main/`` and exposes
helpers for the dashboard API:

- ``fetch_registry()`` — returns the registry as a dict, served from an
  in-process cache with ETag-aware revalidation. Network errors fall back to
  the most recently cached registry so a brief GitHub outage doesn't blank
  the catalog page.
- ``fetch_manifest(name)`` / ``fetch_readme(name)`` — on-demand single-MCP
  fetches, also cached for a short TTL.
- ``augment_entry(entry, ...)`` — adds local platform state to a registry
  entry (``installed``, ``installed_version``, ``enabled_for_agents``,
  ``pending_request``).

This module is read-only catalog access; :func:`fetch_manifest` is also reused
by the dashboard install API (``api/mcp/community.py``).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from services.community import catalog_trust
from services.infra import archive_read
from services.mcp import mcp_manifest_types as _mt

logger = logging.getLogger("otodock.community-catalog")


# Catalog URLs are env-overridable for DEV/TEST only (point an install at a
# staging catalog or a local static server); production installs use the
# defaults. Not documented in config.env.
import os as _os

REGISTRY_RAW_URL = _os.environ.get("OTODOCK_MCPS_CATALOG_REGISTRY_URL") or (
    "https://raw.githubusercontent.com/OtoDock/community-mcps/main/registry.json"
)
MCP_RAW_BASE = _os.environ.get("OTODOCK_MCPS_CATALOG_RAW_BASE") or (
    "https://raw.githubusercontent.com/OtoDock/community-mcps/main"
)

# Standalone skill packages live in their own catalog repo (same layout:
# registry.json + one folder per package). Entries sit under a "skills" key.
SKILLS_REGISTRY_RAW_URL = _os.environ.get("OTODOCK_SKILLS_CATALOG_REGISTRY_URL") or (
    "https://raw.githubusercontent.com/OtoDock/community-skills/main/registry.json"
)
SKILLS_RAW_BASE = _os.environ.get("OTODOCK_SKILLS_CATALOG_RAW_BASE") or (
    "https://raw.githubusercontent.com/OtoDock/community-skills/main"
)

# Short TTL keeps the dashboard snappy on repeated opens but lets a registry
# bump propagate within a minute. Long enough that an admin clicking around
# doesn't hammer GitHub raw with serialized requests.
REGISTRY_CACHE_TTL_SECONDS = 60
MANIFEST_CACHE_TTL_SECONDS = 300
README_CACHE_TTL_SECONDS = 300

# GitHub raw responses are tiny (registry < 50KB; manifests < 5KB; READMEs
# rarely > 10KB). A 10s timeout is generous; anything slower means GitHub
# itself is degraded and we should fall back to the stale cached entry.
HTTP_TIMEOUT_SECONDS = 10.0

# A catalog's repository archive (``get_archive``) and what its unpack may
# hold (``archive_read``): a catalog is a few MB of a few hundred files, so
# the caps leave it room and stop an archive built to exhaust memory.
CATALOG_ARCHIVE_MAX_BYTES = 64 * 1024 * 1024
CATALOG_UNPACKED_MAX_BYTES = 128 * 1024 * 1024
CATALOG_MAX_MEMBERS = 10_000
CATALOG_MEMBER_MAX_BYTES = 32 * 1024 * 1024


def platform_version_ok(required: str | None) -> bool:
    """True when this platform satisfies a catalog entry's ``platform_min_version``.

    Missing/unparseable values are COMPATIBLE — most registry entries predate
    enforcement. Compare is semver-prefix ``>=`` (a ``1.4.0``-pinned template
    must pass on a 1.4.0 platform: the first-boot default-assistant install
    depends on the equality case). Dev suffixes (``1.4.0-dev``) compare by
    their numeric prefix.
    """
    if not required:
        return True
    import config as app_config
    current = (getattr(app_config, "PINNED_OTODOCK_VERSION", "") or "").strip()
    def _parse(v: str) -> tuple[int, int, int] | None:
        m = re.match(r"^(\d+)\.(\d+)\.(\d+)", v.strip())
        return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]
    req = _parse(required)
    cur = _parse(current)
    if req is None or cur is None:
        return True
    return cur >= req


def require_platform_compat(name: str, required: str | None) -> None:
    """Raise a clear 400 when a catalog entry needs a newer platform."""
    if platform_version_ok(required):
        return
    from fastapi import HTTPException

    import config as app_config
    raise HTTPException(
        400,
        f"'{name}' needs OtoDock {required} or newer, and this install is "
        f"{app_config.PINNED_OTODOCK_VERSION}. Upgrade OtoDock first.",
    )


@dataclass
class _CacheEntry:
    """One cached HTTP fetch result."""

    value: Any
    fetched_at: float = 0.0
    etag: str | None = None


# Module-level caches. Async-safe via the lock below.
_registry_cache: _CacheEntry = _CacheEntry(value=None)
_manifest_cache: dict[str, _CacheEntry] = {}
_readme_cache: dict[str, _CacheEntry] = {}
_skills_registry_cache: _CacheEntry = _CacheEntry(value=None)
_skills_manifest_cache: dict[str, _CacheEntry] = {}
_skills_readme_cache: dict[str, _CacheEntry] = {}
_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------

# Every catalog's DEV/TEST override (this module's and the agents catalog's).
_CATALOG_OVERRIDES = (
    "OTODOCK_MCPS_CATALOG_REGISTRY_URL", "OTODOCK_MCPS_CATALOG_RAW_BASE",
    "OTODOCK_SKILLS_CATALOG_REGISTRY_URL", "OTODOCK_SKILLS_CATALOG_RAW_BASE",
    "OTODOCK_AGENTS_CATALOG_REGISTRY_URL", "OTODOCK_AGENTS_CATALOG_RAW_BASE",
    "OTODOCK_AGENTS_CATALOG_TARBALL_URL", "OTODOCK_AGENTS_CATALOG_TARBALL_FALLBACK_URL",
)


def http_client(**kwargs) -> httpx.AsyncClient:
    """The client of every catalog fetch: GitHub's public hosts, so the
    dial is checked (``pinned_http.public_only``). An install pointed at a
    DEV/TEST override (a staging catalog, a local static server) keeps the
    plain client."""
    if any(_os.environ.get(k) for k in _CATALOG_OVERRIDES):
        return httpx.AsyncClient(**kwargs)
    from services.infra import pinned_http
    return pinned_http.checked_pool(pinned_http.public_only, **kwargs)


def load_refusal(what: str, url: str, exc: BaseException) -> str:
    """The sentence a person reads when the ``what`` at ``url`` could not be
    loaded, by cause: unreachable, not there, unreadable, anything else. No
    sentence names an address: the host this server must reach goes to the
    log, for the admin. A list that did not pass OtoDock's check, or an
    older one, answers its own sentence."""
    if isinstance(exc, (catalog_trust.CatalogRefused, catalog_trust.CatalogStale)):
        return exc.sentence
    host = urlsplit(url).hostname or url
    if isinstance(exc, httpx.TransportError):
        logger.warning("could not load the %s: this server could not reach %s", what, host)
        return f"Could not load the {what}."
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
        logger.warning("the %s was not found at %s", what, host)
        return f"The {what} was not found."
    if isinstance(exc, ValueError):
        return f"The {what} could not be read. Try again in a minute."
    return f"Could not load the {what}. Try again in a minute."


async def get_archive(client: httpx.AsyncClient, url: str, **kwargs: Any) -> bytes:
    """A catalog's repository archive at ``url``, streamed through
    ``client`` (``kwargs`` go to the request). An error status raises
    ``httpx.HTTPStatusError``. A body past ``CATALOG_ARCHIVE_MAX_BYTES``
    raises ``archive_read.ArchiveTooLarge`` (a ``ValueError``) as soon as it
    passes, never read whole."""
    body = bytearray()
    async with client.stream("GET", url, **kwargs) as resp:
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > CATALOG_ARCHIVE_MAX_BYTES:
                raise archive_read.ArchiveTooLarge(
                    f"The catalog's download is larger than {CATALOG_ARCHIVE_MAX_BYTES // (1024 * 1024)} MB.")
    return bytes(body)


async def _http_get_json(url: str, etag: str | None) -> tuple[Any | None, str | None, int]:
    """GET a JSON URL with optional ETag. Returns (json, new_etag, status).

    Status 304 means "use the cached body". 200 means "use the new body".
    Other statuses raise.
    """
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    async with http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.json(), resp.headers.get("etag"), resp.status_code


async def _http_get_body(url: str, etag: str | None) -> tuple[bytes | None, str | None, int]:
    """GET a catalog's list as its bytes, with optional ETag: the check
    reads the body itself (``catalog_trust.accepted``)."""
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    async with http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.content, resp.headers.get("etag"), resp.status_code


async def _http_get_text(url: str, etag: str | None) -> tuple[str | None, str | None, int]:
    """GET a text URL with optional ETag."""
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    async with http_client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code == 304:
        return None, etag, 304
    resp.raise_for_status()
    return resp.text, resp.headers.get("etag"), resp.status_code


async def fetch_registry() -> dict[str, Any]:
    """Return the parsed ``registry.json`` from the community-mcps repo.

    Cached for ~60s; revalidated via ETag once the TTL is up. If the network
    fails and we have a previously cached registry, we return the stale value
    rather than 500ing the dashboard. The cache holds only a list that passed
    ``catalog_trust.accepted``: a refused one drops the cached copy and its
    ETag and raises ``CatalogRefused``; an older one serves the cached copy,
    else raises ``CatalogStale``.
    """
    now = time.monotonic()
    cached = _registry_cache.value
    if cached is not None and now - _registry_cache.fetched_at < REGISTRY_CACHE_TTL_SECONDS:
        return cached

    async with _lock:
        # Recheck inside the lock — another coroutine may have refreshed.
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
                # Unexpected — 304 without a prior body. Treat as miss.
                raise RuntimeError("registry GET returned no body and no cache")
            body = await catalog_trust.accepted("mcps", REGISTRY_RAW_URL, raw)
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
                    "Failed to refresh community registry (%s) — serving stale cache",
                    exc,
                )
                return _registry_cache.value
            logger.error("Failed to load community registry and no cache available: %s", exc)
            raise


async def fetch_manifest(name: str) -> dict[str, Any]:
    """Return the parsed ``manifest.json`` for one community MCP."""
    url = f"{MCP_RAW_BASE}/{name}/manifest.json"
    cached = _manifest_cache.get(name)
    now = time.monotonic()
    if cached is not None and cached.value is not None and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
        return cached.value

    async with _lock:
        cached = _manifest_cache.get(name)
        now = time.monotonic()
        if cached is not None and cached.value is not None and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
            return cached.value

        body, etag, status = await _http_get_json(url, cached.etag if cached else None)
        if status == 304 and cached is not None and cached.value is not None:
            cached.fetched_at = now
            return cached.value
        entry = _CacheEntry(value=body, fetched_at=now, etag=etag)
        _manifest_cache[name] = entry
        return cast("dict[str, Any]", body)  # None only for a 304, answered above


async def fetch_readme(name: str) -> str:
    """Return the markdown ``README.md`` for one community MCP."""
    url = f"{MCP_RAW_BASE}/{name}/README.md"
    cached = _readme_cache.get(name)
    now = time.monotonic()
    if cached is not None and cached.value is not None and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
        return cached.value

    async with _lock:
        cached = _readme_cache.get(name)
        now = time.monotonic()
        if cached is not None and cached.value is not None and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
            return cached.value

        body, etag, status = await _http_get_text(url, cached.etag if cached else None)
        if status == 304 and cached is not None and cached.value is not None:
            cached.fetched_at = now
            return cached.value
        entry = _CacheEntry(value=body, fetched_at=now, etag=etag)
        _readme_cache[name] = entry
        return body or ""


async def fetch_skills_registry() -> dict[str, Any]:
    """Return the parsed ``registry.json`` from the community-skills repo.

    Same caching/ETag/stale-fallback scheme as :func:`fetch_registry`, with
    one deliberate difference: when the registry is unreachable AND uncached,
    this returns an EMPTY catalog flagged ``catalog_unreachable`` instead of
    raising — a fresh install (or a pre-repo-publish dev box) must show an
    empty Skills catalog with a banner, never an erroring tab. A list that
    did not pass ``catalog_trust.accepted`` drops the cached copy and its
    ETag and answers the empty catalog with the refusal's sentence in
    ``catalog_refused``; an older one serves the cached copy, else the
    empty catalog.
    """
    now = time.monotonic()
    cached = _skills_registry_cache.value
    if cached is not None and now - _skills_registry_cache.fetched_at < REGISTRY_CACHE_TTL_SECONDS:
        return cached

    async with _lock:
        now = time.monotonic()
        if _skills_registry_cache.value is not None and now - _skills_registry_cache.fetched_at < REGISTRY_CACHE_TTL_SECONDS:
            return _skills_registry_cache.value

        try:
            raw, etag, status = await _http_get_body(
                SKILLS_REGISTRY_RAW_URL, _skills_registry_cache.etag,
            )
            if status == 304 and _skills_registry_cache.value is not None:
                _skills_registry_cache.fetched_at = now
                return _skills_registry_cache.value
            if raw is None:
                raise RuntimeError("skills registry GET returned no body and no cache")
            body = await catalog_trust.accepted("skills", SKILLS_REGISTRY_RAW_URL, raw)
            _skills_registry_cache.value = body
            _skills_registry_cache.fetched_at = now
            _skills_registry_cache.etag = etag
            return body
        except catalog_trust.CatalogRefused as refusal:
            _skills_registry_cache.value, _skills_registry_cache.etag = None, None
            _skills_registry_cache.fetched_at = 0.0
            return {"skills": [], "catalog_unreachable": True, "catalog_refused": refusal.sentence}
        except catalog_trust.CatalogStale:
            if _skills_registry_cache.value is not None:
                _skills_registry_cache.fetched_at = now
                return _skills_registry_cache.value
            return {"skills": [], "catalog_unreachable": True}
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
            if _skills_registry_cache.value is not None:
                logger.warning(
                    "Failed to refresh community skills registry (%s) — "
                    "serving stale cache", exc,
                )
                return _skills_registry_cache.value
            logger.warning(
                "Community skills registry unavailable and uncached (%s) — "
                "serving empty catalog", exc,
            )
            return {"skills": [], "catalog_unreachable": True}


async def fetch_skills_manifest(name: str) -> dict[str, Any]:
    """Return the parsed ``manifest.json`` for one community skill package."""
    url = f"{SKILLS_RAW_BASE}/{name}/manifest.json"
    return await _fetch_cached_json(url, _skills_manifest_cache, name)


async def fetch_skills_readme(name: str) -> str:
    """Return the markdown ``README.md`` for one community skill package."""
    url = f"{SKILLS_RAW_BASE}/{name}/README.md"
    cached = _skills_readme_cache.get(name)
    now = time.monotonic()
    if cached is not None and cached.value is not None and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
        return cached.value
    async with _lock:
        cached = _skills_readme_cache.get(name)
        now = time.monotonic()
        if cached is not None and cached.value is not None and now - cached.fetched_at < README_CACHE_TTL_SECONDS:
            return cached.value
        body, etag, status = await _http_get_text(url, cached.etag if cached else None)
        if status == 304 and cached is not None and cached.value is not None:
            cached.fetched_at = now
            return cached.value
        _skills_readme_cache[name] = _CacheEntry(value=body, fetched_at=now, etag=etag)
        return body or ""


async def _fetch_cached_json(url: str, cache: dict[str, _CacheEntry],
                             key: str) -> dict[str, Any]:
    """Shared per-key JSON fetch with the manifest TTL + ETag scheme."""
    cached = cache.get(key)
    now = time.monotonic()
    if cached is not None and cached.value is not None and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
        return cached.value
    async with _lock:
        cached = cache.get(key)
        now = time.monotonic()
        if cached is not None and cached.value is not None and now - cached.fetched_at < MANIFEST_CACHE_TTL_SECONDS:
            return cached.value
        body, etag, status = await _http_get_json(url, cached.etag if cached else None)
        if status == 304 and cached is not None and cached.value is not None:
            cached.fetched_at = now
            return cached.value
        cache[key] = _CacheEntry(value=body, fetched_at=now, etag=etag)
        return cast("dict[str, Any]", body)  # None only for a 304, answered above


# ---------------------------------------------------------------------------
# Augmentation — adds local platform state to a registry entry
# ---------------------------------------------------------------------------

def normalized_manifest_hash(manifest: dict) -> str:
    """Stable hash of an MCP manifest, ignoring the locally-pinned fields.

    node/python community MCPs are unpinned in the catalog; on install the proxy
    pins ``version`` + ``server.source`` into the LOCAL manifest (the ONLY two
    fields it mutates — see ``mcp_pin.pin_manifest``). Dropping exactly
    those two makes a freshly-installed manifest hash-equal to its catalog source,
    so any OTHER catalog edit (args, oauth, skills, version_constraint, …) shows up
    as a changed hash → a detectable "integration update".

    This is a CONTRACT: the community-mcps ``scripts/generate-registry.py`` computes
    the identical hash for each ``registry.json`` entry. The serialization is pinned
    (``sort_keys``, compact ``separators``, ``ensure_ascii=True``) so the contributor's
    manifest formatting and the proxy's ``json.dumps(indent=2)`` rewrite both collapse
    to the same bytes. Any change here MUST be mirrored in both repos' generators.
    """
    m = copy.deepcopy(manifest)
    m.pop("version", None)
    server = m.get("server")
    if isinstance(server, dict):
        server.pop("source", None)
    blob = json.dumps(m, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _catalog_is_newer(catalog_version, local_version) -> bool:
    """True iff the catalog version is strictly newer than the installed one.

    Uses PEP 440 / semver ordering so an MCP whose installed version moved PAST
    the catalog (an npm/pypi MCP auto-updated from its own registry, where the
    catalog only pins the seed version) is never flagged as a bogus downgrade.
    Falls back to inequality when a version string isn't parseable (e.g. a
    non-semver docker tag), preserving the old "any change" behaviour there.
    """
    if not catalog_version or not local_version:
        return False
    try:
        from packaging.version import Version
        return Version(str(catalog_version)) > Version(str(local_version))
    except (ImportError, ValueError):
        return str(catalog_version) != str(local_version)


def augment_entry(
    entry: dict[str, Any],
    installed_versions: dict[str, str],
    enabled_for_agents: dict[str, list[str]],
    pending_requests: dict[tuple[str, str], int] | None = None,
    agent_slug: str | None = None,
    installed_manifest_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a new dict that merges a catalog entry with local platform state.

    Adds:
    - ``installed`` (bool): whether the platform already has this MCP locally.
    - ``installed_version`` (str | None): version reported by the local
      manifest, if installed.
    - ``update_available`` (bool): true if the catalog version is strictly NEWER
      than the installed one (docker, git+; not merely different) OR — for
      node/python, whose catalog version is empty (unbounded), and for docker
      and git+ under the same version — the catalog **integration manifest**
      changed (``manifest_hash`` differs from the installed one) or the
      source's detail the hash leaves out did (a git+ ref, a pypi: source's
      extras). A package-version update for node/python is detected
      separately by the registry probe in ``mcp_updater.detect_available_updates``
      (Browse has no network), so this surface only reflects catalog-derived
      signals.
    - ``trust`` (str): the catalog's tier for the entry (``trust_tier``).
    - ``enabled_for_agents`` (list[str]): agent slugs that have this MCP
      assigned via the manager UI.
    - ``pending_request`` (int | None): open request id when
      ``agent_slug`` is provided and a request exists for this (mcp, agent);
      otherwise ``None``.
    - ``pending_request_count`` (int): number of open requests across all
      agents (admin context only — useful for surfacing "3 pending" badges).
    """
    name = entry["name"]
    local_version = installed_versions.get(name)
    installed = local_version is not None
    catalog_version = entry.get("version")
    update_available = bool(installed and _catalog_is_newer(catalog_version, local_version))
    # The version compare never fires for node/python (catalog version "",
    # unbounded) and misses a docker entry whose manifest changed under the
    # same image tag — flag instead when the catalog integration manifest
    # changed. Guarded: both hashes present (a stale registry.json without
    # ``manifest_hash`` must not false-flag), and only for entries the updater
    # can converge (see ``manifest_hash_signal_applies``). A docker install
    # AHEAD of the catalog always mismatches (the image tag is in the hash)
    # and the converge would be a downgrade, so the signal needs the same
    # version, as ``mcp_updater.detect_available_updates`` requires.
    entry_rt = _mt.runtime_of(entry.get("runtime"))
    # A container and a git+ entry carry their version of record in the
    # catalog: the hash signal needs the same version (an install ahead of
    # the catalog is never an update).
    pinned_entry = bool(entry_rt and entry_rt.container) or is_git_source(entry.get("source"))
    same_version = not pinned_entry or str(catalog_version) == str(local_version)
    if (
        installed
        and not update_available
        and installed_manifest_hashes
        and manifest_hash_signal_applies(entry)
        and same_version
    ):
        catalog_hash = entry.get("manifest_hash")
        installed_hash = installed_manifest_hashes.get(name)
        if catalog_hash and installed_hash and catalog_hash != installed_hash:
            update_available = True
    # What the hash cannot see: a git+ ref or the extras of a pypi: source.
    if installed and not update_available and same_version:
        from services.mcp import mcp_registry
        local = mcp_registry.get_manifest(name)
        if local is not None and source_detail_differs(local.server.source, entry.get("source")):
            update_available = True
    # An entry whose source moved is not an update the Browse button can
    # apply (the install gate refuses it): the MCP Servers page carries the
    # switch. Judged only when the registry names the entry's identity.
    source_changed = False
    if installed and update_available:
        from services.community import mcp_source_swap
        from services.mcp import mcp_registry
        to_identity = mcp_source_swap.entry_identity(entry)
        local = mcp_registry.get_manifest(name)
        raw = mcp_source_swap._read_manifest(local.mcp_dir) if local is not None else None
        if to_identity is not None and raw is not None:
            from_identity = mcp_source_swap.manifest_identity(raw)
            if mcp_source_swap.judged(from_identity) and from_identity != to_identity:
                update_available = False
                source_changed = True
    # A git+ entry the catalog pins to a tag or a branch is one the install
    # from the catalog refuses (a ref can move upstream with no catalog
    # change): no button until the catalog pins a commit.
    catalog_unpinned = False
    if installed and update_available and is_git_source(entry.get("source")):
        from services.community import community_installer
        if not community_installer.git_ref_is_commit(entry.get("source")):
            update_available = False
            catalog_unpinned = True
    pending_request: int | None = None
    pending_request_count = 0
    if pending_requests is not None:
        if agent_slug:
            pending_request = pending_requests.get((name, agent_slug))
        for (mcp_name_key, _agent), _rid in pending_requests.items():
            if mcp_name_key == name:
                pending_request_count += 1
    return {
        **entry,
        "installed": installed,
        "installed_version": local_version,
        "update_available": update_available,
        "source_changed": source_changed,
        "catalog_unpinned": catalog_unpinned,
        "enabled_for_agents": sorted(enabled_for_agents.get(name, [])),
        "pending_request": pending_request,
        "pending_request_count": pending_request_count,
        "platform_compat_ok": platform_version_ok(entry.get("platform_min_version")),
        "trust": trust_tier(entry),
    }


def _collect_installed_versions() -> dict[str, str]:
    """Build a ``{mcp_name: version}`` map of every locally installed MCP.

    Reads from :mod:`services.mcp.mcp_registry`; doesn't touch the DB. Both
    community and non-community MCPs are included — a catalog entry only
    matches by ``name``.
    """
    from services.mcp import mcp_registry

    manifests = mcp_registry.get_all_manifests()
    return {name: m.version for name, m in manifests.items()}


NON_CONVERGEABLE_SOURCE_PREFIXES = ("remote:",)


def manifest_hash_signal_applies(entry: dict[str, Any]) -> bool:
    """Whether a catalog ``manifest_hash`` mismatch is an update the updater can
    apply: npm/pypi and git+ entries converge to the catalog folder (a git+
    one at the weekly run when the catalog pins a commit, else only on an
    admin's Update), docker entries re-fetch it; skill
    packages (runtime ``none``) reinstall from theirs. Remote entries have no
    converge path, so a mismatch there would badge an update nobody can run:
    they pick up manifest changes with a reinstall."""
    rt = _mt.runtime_of(entry.get("runtime"))
    if rt is None:
        return False
    if not rt.process:
        return True
    return not str(entry.get("source") or "").startswith(NON_CONVERGEABLE_SOURCE_PREFIXES)


def is_git_source(source: Any) -> bool:
    return isinstance(source, str) and source.startswith("git+")


def source_detail_differs(installed_source: Any, catalog_source: Any) -> bool:
    """Whether the catalog's source names the same package with another
    detail the manifest hash cannot see (it leaves ``server.source`` out): a
    git+ ref, or the extras of a ``pypi:`` source (compared as PEP 685 sets,
    so an order or case difference is none). The package itself is the
    source pass's (``mcp_source_swap``), never judged here."""
    from services.mcp import mcp_installer
    if not isinstance(installed_source, str) or not isinstance(catalog_source, str):
        return False
    if is_git_source(installed_source) and is_git_source(catalog_source):
        mine = mcp_installer.parse_source(installed_source)
        theirs = mcp_installer.parse_source(catalog_source)
        return bool(mine and theirs and theirs.version and mine.version != theirs.version)
    if installed_source.startswith("pypi:") and catalog_source.startswith("pypi:"):
        mine = mcp_installer.parse_source(installed_source)
        theirs = mcp_installer.parse_source(catalog_source)
        if mine is None or theirs is None:
            return False
        return mcp_installer.normalized_extras(mine) != mcp_installer.normalized_extras(theirs)
    return False


# The catalog's word on who stands behind an entry (``registry.json``'s
# ``trust``): OtoDock wrote or forked it, a vendor or a maintained upstream
# ships it and the catalog reviewed it, or a community package that follows
# its upstream. An entry the catalog has not tagged, or a word this platform
# does not know, reads third-party. Nothing gates on it; Browse shows it.
TRUST_TIERS = ("first-party", "maintained", "third-party")


def trust_tier(entry: dict[str, Any]) -> str:
    value = entry.get("trust")
    return value if value in TRUST_TIERS else "third-party"


def _collect_installed_manifest_hashes() -> dict[str, str]:
    """Build a ``{mcp_name: normalized_manifest_hash}`` map for installed
    node/python/docker MCPs, read from each install's raw ``manifest.json``.

    The in-memory ``McpManifest`` dataclass is lossy (drops unknown keys, applies
    defaults), so the hash must come from the file — hence raw reads here. Used by
    :func:`augment_entry` to flag catalog integration-manifest changes for the
    Browse UI (git+/remote hashes are collected too but never applied, see
    :func:`manifest_hash_signal_applies`).
    """
    from services.mcp import mcp_registry

    out: dict[str, str] = {}
    for name, m in mcp_registry.get_all_manifests().items():
        if _mt.runtime_of(getattr(m.server, "runtime", "")) is None:
            continue
        try:
            data = json.loads((Path(m.mcp_dir) / "manifest.json").read_text())
            out[name] = normalized_manifest_hash(data)
        except (OSError, ValueError):
            continue
    return out


async def collect_local_state() -> tuple[
    dict[str, str],
    dict[str, list[str]],
    dict[tuple[str, str], int],
    dict[str, str],
]:
    """Snapshot the local state needed to augment catalog entries.

    Returns ``(installed_versions, enabled_for_agents, pending_requests,
    installed_manifest_hashes)`` where:

    - ``installed_versions[mcp_name]`` = the local manifest's version.
    - ``enabled_for_agents[mcp_name]`` = list of agent slugs that have
      enabled the MCP via the manager UI.
    - ``pending_requests[(mcp_name, agent_slug)]`` = open request id (any
      state in :data:`storage.mcp.mcp_request_store.OPEN_STATES`).
    - ``installed_manifest_hashes[mcp_name]`` = normalized manifest hash for
      installed node/python MCPs (for integration-change detection in Browse).
    """
    from storage.mcp import mcp_request_store, mcp_store

    installed_versions = await asyncio.to_thread(_collect_installed_versions)
    installed_manifest_hashes = await asyncio.to_thread(_collect_installed_manifest_hashes)
    all_agent_mcps = await asyncio.to_thread(mcp_store.get_all_manager_enabled_mcps)
    enabled_for_agents: dict[str, list[str]] = {}
    for agent_name, mcp_names in all_agent_mcps.items():
        for mcp_name in mcp_names:
            enabled_for_agents.setdefault(mcp_name, []).append(agent_name)
    pending_requests = await asyncio.to_thread(mcp_request_store.open_requests_by_pair)
    return installed_versions, enabled_for_agents, pending_requests, installed_manifest_hashes
