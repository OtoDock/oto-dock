"""The community catalog's tarball: its address and timeout, the fetch with the rate-limit
sentence, one MCP's folder extracted from it by its manifest name, and the name check.
``checked_folder`` is the one road from the MCPs' or the skills' tarball to an install."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tarfile
from pathlib import Path

import httpx
from fastapi import HTTPException

from core.config import deployment
from services.infra import archive_read, path_confinement

logger = logging.getLogger("otodock.community-installer")


# GitHub tarball endpoint. Follows a 302 to a codeload CDN URL — httpx
# follows redirects by default. The whole repo is ~50KB right now; even at
# 10x growth it stays trivial to download for one install. The env override
# pairs with the registry and raw-base knobs of ``community_catalog`` (a
# local mirror serves all three or none).
CATALOG_TARBALL_URL = os.environ.get("OTODOCK_MCPS_CATALOG_TARBALL_URL") or (
    "https://api.github.com/repos/OtoDock/community-mcps/tarball/main"
)


TARBALL_FETCH_TIMEOUT_SECONDS = 30.0


def _is_safe_name(name: str) -> bool:
    """Allow only ``[a-z0-9_-]`` so a malicious name can't escape the
    tarball-extraction path or sneak ``..`` into target paths, and never a
    name the resolver reads as an address or as this machine
    (``deployment.address_like``): a Docker MCP is dialled by its name."""
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name)) and not deployment.address_like(name)


# GitHub's answers when it rate-limits an address (unauthenticated calls).
_GITHUB_LIMITED = (403, 429)


async def _fetch_catalog_tarball(url: str = CATALOG_TARBALL_URL) -> bytes:
    """GET a catalog repo tarball as raw bytes (community-mcps by default;
    the skills installer passes its own catalog URL)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "otodock-platform/community-installer",
    }
    from services.community import community_catalog
    try:
        async with httpx.AsyncClient(timeout=TARBALL_FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
            return await community_catalog.get_archive(client, url, headers=headers)
    except archive_read.ArchiveTooLarge as exc:
        raise HTTPException(502, "The community list's download is larger than 64 MB.") from exc
    except httpx.HTTPError as exc:
        logger.warning("Download of the catalog %s failed: %s", url, exc)
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
        if status in _GITHUB_LIMITED:
            raise HTTPException(
                502, "GitHub is limiting downloads from this server. Try again in an hour.",
            ) from exc
        if status == 404:
            raise HTTPException(
                502, "The community list's files were not found. Run Check updates and try again.",
            ) from exc
        raise HTTPException(
            502,
            "Could not download from the community list. "
            "This server must reach api.github.com and codeload.github.com.",
        ) from exc


async def checked_folder(catalog: str, name: str, dest: Path) -> tuple[Path | None, dict | None]:
    """One MCP's or skill package's folder out of ``catalog``'s tarball
    (``mcps`` or ``skills``, each at its own address) into ``dest``, with
    its entry in the tarball's own list. From
    OtoDock's catalog the list is verified before any member is read and the
    folder is checked against its entry; a refusal, or an older list, is the
    502 of its sentence. A name the list does not hold answers
    ``(None, None)``, as a name the tarball lacks. From an address of the
    install's own: the folder as extracted, and its entry from the
    tarball's list as it is."""
    from services.community import catalog_trust
    if catalog == "mcps":
        url = CATALOG_TARBALL_URL
    elif catalog == "skills":
        from services.community.skills_installer import SKILLS_TARBALL_URL as url
    else:
        raise ValueError(f"no tarball of a catalog named {catalog!r}")
    tarball = await _fetch_catalog_tarball(url)
    try:
        doc = await catalog_trust.snapshot(catalog, url, tarball)
        if doc is None:
            folder = await asyncio.to_thread(_extract_mcp_subfolder, tarball, name, dest)
            listed = await asyncio.to_thread(catalog_trust.unchecked_list, tarball)
            return folder, catalog_trust.entry_of(listed, catalog, catalog, name) if listed else None
        entry = catalog_trust.entry_of(doc, catalog, catalog, name)
        if entry is None:
            return None, None
        folder = await catalog_trust.checked_entry_folder(catalog, doc, tarball, catalog, name, dest)
        return folder, entry
    except (catalog_trust.CatalogRefused, catalog_trust.CatalogStale) as exc:
        raise catalog_trust.refusal_http(exc) from exc


def _extract_mcp_subfolder(tarball: bytes, mcp_name: str, dest: Path) -> Path | None:
    """Extract the catalog folder for ``mcp_name`` from the repo tarball into ``dest``.

    The folder usually shares the MCP's name, but the authoritative id is the
    ``name`` inside each folder's ``manifest.json`` and the two can differ —
    the catalog folder ``workspace-mcp`` ships manifest name
    ``google-workspace`` — so when no folder matches the name directly, fall
    back to scanning the top-level manifests for the matching name. Returns
    the path to the extracted MCP folder, or ``None`` when neither lookup
    matches.
    """
    # Tarball layout: <owner>-<repo>-<sha>/<folder>/...
    from services.community import community_catalog
    with archive_read.open_tar_gz(tarball, max_unpacked=community_catalog.CATALOG_UNPACKED_MAX_BYTES) as tf:
        # The whole listing under the catalog's caps before anything is written.
        members = archive_read.members(tf, max_members=community_catalog.CATALOG_MAX_MEMBERS,
                                       max_member_bytes=community_catalog.CATALOG_MEMBER_MAX_BYTES)
        if not members:
            return None
        prefix = members[0].name.split("/", 1)[0]
        folder: str | None
        folder = mcp_name
        if not any(
            m.name == f"{prefix}/{folder}" or m.name.startswith(f"{prefix}/{folder}/")
            for m in members
        ):
            folder = _folder_for_manifest_name(tf, members, prefix, mcp_name)
            if folder is None:
                return None
        prefix_with_mcp = f"{prefix}/{folder}/"

        wanted: list[tarfile.TarInfo] = []
        for m in members:
            if m.name == f"{prefix}/{folder}" or m.name.startswith(prefix_with_mcp):
                # Strip the prefix from the entry name so extraction lands
                # under ``dest/`` directly with no nested ``<sha>/`` wrapper.
                stripped = m.name[len(prefix) + 1:]
                if not stripped:
                    continue
                # Path-traversal guard: a clean relative name, joined below
                # the destination (never the raw member name).
                if stripped.startswith("/"):
                    raise HTTPException(400, f"Invalid tarball entry: {m.name}")
                try:
                    stripped = path_confinement.normalize_rel_path(stripped)
                    target_path = path_confinement.join_under(dest, stripped)
                except path_confinement.PathOutsideRoot as exc:
                    raise HTTPException(400, f"Invalid tarball entry: {m.name}") from exc
                m_copy = tarfile.TarInfo(name=stripped)
                m_copy.type = m.type
                m_copy.mode = m.mode
                m_copy.uid = m.uid
                m_copy.gid = m.gid
                m_copy.size = m.size
                m_copy.mtime = m.mtime
                m_copy.linkname = m.linkname
                wanted.append(m_copy)
                # Extract right away while we still have the source member.
                src = tf.extractfile(m) if m.isfile() else None
                if m.isdir():
                    target_path.mkdir(parents=True, exist_ok=True)
                elif m.isfile() and src is not None:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    with target_path.open("wb") as out:
                        shutil.copyfileobj(src, out)
                elif m.issym() or m.islnk():
                    # We don't expect symlinks in catalog MCPs. Skip rather
                    # than raise so a stray symlink doesn't block install.
                    logger.warning("Skipping link entry in catalog tarball: %s", m.name)

        if not wanted:
            return None

    mcp_dir = dest / folder
    return mcp_dir if mcp_dir.is_dir() else None


def _folder_for_manifest_name(
    tf: tarfile.TarFile, members: list, prefix: str, mcp_name: str,
) -> str | None:
    """Top-level tarball folder whose ``manifest.json`` declares ``name == mcp_name``."""
    for m in members:
        parts = m.name.split("/")
        if len(parts) == 3 and parts[2] == "manifest.json" and m.isfile():
            src = tf.extractfile(m)
            if src is None:
                continue
            try:
                data = json.loads(src.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if data.get("name") == mcp_name:
                return parts[1]
    return None
