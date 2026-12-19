"""Standalone skill-package installer (``category: "skill"``).

Installs skill packages from the ``OtoDock/community-skills`` catalog into
``mcps/skills/<folder>`` — the skills twin of ``community_installer``, with
its OWN validation branch (deliberately not the shared MCP pipeline: a
"skill"-labeled package must never reach ``mcp_installer.install_mcp`` and
gain code execution under a lower-risk label).

Hard invariants enforced here:
- ``category == "skill"`` and ``server.runtime/transport == "none"`` —
  a skill package IS a context-only manifest, nothing more;
- non-empty ``skills[]``; every skill id passes the skill-name grammar
  (ids become filesystem path components at materialization) and its
  ``file`` exists inside the package;
- no ``.env`` anywhere (same credential-leak rule as MCP archives);
- package NAME must not collide with any installed non-skill manifest,
  and skill IDS must not collide with skills of any other installed
  provider (the registry namespace is flat);
- every skill markdown is frontmatter-SCRUBBED in place at install —
  ``allowed-tools`` etc. never reach disk (belt-and-braces with the
  scrub at materialization).

Executable content (``scripts/`` — the Agent Skills standard) is
ALLOWED: the agent can already write and run arbitrary code under its
normal permission tiers, so skill scripts add provenance risk, not
capability — controlled by the admin-gated install paths, catalog
curation review, the frontmatter scrub, and the materializer's digest
tamper-repair. ``has_scripts`` is computed here and surfaced as a badge
wherever packages are listed, so the provenance is always visible. (The
pre-1.5 v1 policy rejected non-empty ``scripts/`` outright.)
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import cast

from fastapi import HTTPException

import config
from services.community.community_installer import (
    BackupFailed,
    ProgressCb,
    _apply_extracted_files,
    _emit,
    _existing_enabled_state,
    _is_safe_name,
    _rollback_extracted_files,
)
from services.community.mcp_catalog_fetch import checked_folder
from services.infra.path_confinement import PathOutsideRoot, resolve_under
from services.mcp import mcp_manifest_types as _mt, mcp_registry
from services.mcp.mcp_manifest_types import SKILL_ID_MAX_LEN, SKILL_ID_RE
from storage.mcp import mcp_store

logger = logging.getLogger("otodock.skills-installer")

SKILLS_TARBALL_URL = (
    "https://api.github.com/repos/OtoDock/community-skills/tarball/main"
)


def _validate_skill_package(data: dict, pkg_root: Path) -> list[str]:
    """Validation errors for a skill-package manifest + folder. Empty = valid."""
    errors: list[str] = []
    for field in ("name", "label", "description", "version", "category", "server"):
        if not data.get(field):
            errors.append(f"missing required field: {field}")
    if errors:
        return errors

    if data["category"] != "skill":
        errors.append(f"category must be 'skill', got {data['category']!r}")
    # The manifest name becomes the install FOLDER under mcps/skills/ — the
    # same grammar gate the MCP installer applies, or a crafted name
    # ("../../x", an absolute path) relocates _apply_extracted_files.
    if not _is_safe_name(data["name"]):
        errors.append(
            f"invalid package name {data['name']!r} (lowercase letters/"
            f"digits/hyphens/underscores only)"
        )
    server = data.get("server") or {}
    # Tested invariant: anything else would gain code execution under a
    # lower-risk label. A skill package has no server process (the
    # runtime's ``process`` fact) and no transport.
    rt = _mt.runtime_of(server.get("runtime"))
    if rt is None or rt.process or server.get("transport") != "none":
        errors.append("skill packages must declare server.runtime and "
                      "server.transport as 'none'")

    skills = data.get("skills") or []
    if not skills:
        errors.append("skill packages must declare at least one skill")
    for sk in skills:
        sid = sk.get("id", "")
        if not SKILL_ID_RE.fullmatch(sid or "") or len(sid) > SKILL_ID_MAX_LEN:
            errors.append(f"invalid skill id: {sid!r}")
            continue
        rel = sk.get("file", "")
        # Must stay a RELATIVE path resolving inside the package — an
        # absolute value survives the join (`pkg_root / "/etc/x"` IS
        # "/etc/x") and the scrub step would rewrite that file in place.
        f = None
        if rel and not Path(rel).is_absolute():
            try:
                f = resolve_under(pkg_root / rel, pkg_root)
            except (PathOutsideRoot, OSError, ValueError):
                f = None
        if f is None or not f.is_file():
            errors.append(f"skill {sid}: file {rel!r} not found in package")

    if any(p.is_file() for p in pkg_root.rglob(".env")):
        errors.append("package must not contain .env files")
    return errors


def package_has_scripts(pkg_root: Path) -> bool:
    """True when the package bundles executable content (any non-empty
    ``scripts/`` dir — the Agent Skills convention). Surfaced as a
    provenance badge in the catalog browser / admin Skills page / request
    queue; not a rejection since 2026-08-27 (see module docstring)."""
    return any(
        sub.is_dir() and any(sub.iterdir())
        for sub in pkg_root.rglob("scripts")
    )


# --- What an update changes ---------------------------------------------------

#: The manifest fields a version may change and still change nothing but its
#: skills' text (each skill's ``description`` too); every other field counts.
TEXT_FIELDS = ("version", "label", "description", "tags")
#: Why a version waits for an admin: it is more than its skills' text, or one
#: of its skills would load in every chat.
MORE_THAN_TEXT = "its new version changes more than its skills' text"
LOADS_EVERYWHERE = "one of its skills would load in every chat"
RUNS_ITSELF = "one of its skills would run a command or read a file by itself"
#: What Claude Code (the pinned CLI) runs or reads from a skill's body when
#: the skill loads, with no model choosing it: a shell block or inline
#: command, and a file mention. A version whose skill text holds one waits
#: for an admin. Codex runs nothing from a body
#: (tests/mcp/test_template_skills.py holds the versions read).
SELF_RUNNING = re.compile(r"```!|(?:^|\s)!`[^`]+`|(?:^|\s)@[^\s@]", re.MULTILINE)
#: A package that ships a folder the file step never updates is refused.
PRESERVED_FOLDER = "The skill {label} holds a folder OtoDock does not update."


class WaitsForAdmin(Exception):
    """An unattended update refused before it applied anything: the version
    waits for an admin. ``reason`` is one of the two sentences above."""

    def __init__(self, name: str, version: str, reason: str) -> None:
        super().__init__(f"{name} {version}: {reason}")
        self.name, self.version, self.reason = name, version, reason


def _text_files(manifest: dict) -> set[str]:
    """The declared skill files that are markdown: the only files a text
    change may touch."""
    out = set()
    for sk in manifest.get("skills") or []:
        rel = str(sk.get("file") or "")
        if rel.endswith(".md"):
            out.add(Path(rel).as_posix())
    return out


def _manifest_beyond_text(manifest: dict) -> dict:
    """The manifest with the text fields left out."""
    core = copy.deepcopy(manifest)
    for key in TEXT_FIELDS:
        core.pop(key, None)
    for sk in core.get("skills") or []:
        if isinstance(sk, dict):
            sk.pop("description", None)
    return core


def _file_digests(root: Path, skip: set[str]) -> dict[str, str]:
    """SHA-256 of every file under ``root`` but the manifest, the text files
    and what the file step keeps of an installed folder. A link is a
    difference (``ValueError``): the compare fails closed."""
    from services.community.mcp_folder_swap import _PRESERVE_DIRS, _PRESERVE_FILES
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if here == root:
            dirnames[:] = [d for d in dirnames if d not in _PRESERVE_DIRS]
        for d in dirnames:
            if (here / d).is_symlink():
                raise ValueError(f"a link: {here / d}")
        for f in filenames:
            path = here / f
            rel = path.relative_to(root).as_posix()
            if rel == "manifest.json" or rel in skip or (here == root and f in _PRESERVE_FILES):
                continue
            if path.is_symlink():
                raise ValueError(f"a link: {path}")
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


#: The package's own page, which no session reads: it counts as text.
PACKAGE_PAGE = "README.md"


def text_only_change(installed_root: Path, new_root: Path, old_manifest: dict,
                     new_manifest: dict) -> str | None:
    """None when ``new_root`` changes nothing of the installed package but its
    skills' text (the declared markdown files and the text fields) and its
    page (``README.md`` at its root), else the reason it is more. Fails
    closed: an unreadable file is a difference."""
    try:
        if _manifest_beyond_text(old_manifest) != _manifest_beyond_text(new_manifest):
            return MORE_THAN_TEXT
        text = _text_files(new_manifest)
        if text != _text_files(old_manifest):
            return MORE_THAN_TEXT
        skip = text | {PACKAGE_PAGE}
        if _file_digests(installed_root, skip) != _file_digests(new_root, skip):
            return MORE_THAN_TEXT
        if any(SELF_RUNNING.search((new_root / rel).read_text(encoding="utf-8")) for rel in sorted(text)):
            return RUNS_ITSELF
    except (OSError, ValueError):
        logger.warning("skill package %s: its files could not be compared", new_manifest.get("name"),
                       exc_info=True)
        return MORE_THAN_TEXT
    return None


def becomes_always_loaded(old_manifest: dict, new_manifest: dict) -> bool:
    """True when a skill of the new version loads in every chat and did not
    before (a new skill that does, too)."""
    before = {sk.get("id"): sk.get("loading") for sk in old_manifest.get("skills") or [] if isinstance(sk, dict)}
    return any(sk.get("loading") == "always" and before.get(sk.get("id")) != "always"
               for sk in new_manifest.get("skills") or [] if isinstance(sk, dict))


def _ships_a_preserved_folder(pkg_root: Path) -> bool:
    from services.community.mcp_folder_swap import _PRESERVE_DIRS
    return any((pkg_root / d).exists() for d in _PRESERVE_DIRS)


def _installed_manifest(existing) -> dict:
    """The installed package's own ``manifest.json`` (empty when unreadable,
    which the compare reads as a difference)."""
    try:
        data = json.loads((existing.mcp_dir / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#: The mark of the package versions the admins were told wait for them.
WAITS_TOLD = "skill_waits_told"
WAITS_TITLE = "A skill waits for an admin"


def _told_key(name: str, version: str) -> str:
    return f"{name}@{version}"


async def catalog_version(name: str) -> str:
    """The version the skills catalog gives ``name`` now, which is the one
    that waits and the one the weekly run names; empty when the catalog
    cannot be read or does not list it."""
    from services.community import community_catalog
    try:
        registry = await community_catalog.fetch_skills_registry()
    except (AttributeError, TypeError):
        return ""
    entry = next((e for e in registry.get("skills", []) if isinstance(e, dict) and e.get("name") == name), None)
    return str((entry or {}).get("version") or "")


async def tell_admins_waiting_once(name: str, version: str, body: str) -> bool:
    """One notice to the admins per package and version that waits for them,
    from an agent's update or the weekly job alike. True when it was sent."""
    return await tell_admins_waiting([(name, version, body)]) == 1


async def tell_admins_waiting(items: list[tuple[str, str, str]]) -> int:
    """One notice naming each ``(package, version, line)`` the admins were
    not told of before; the count of lines it named. The mark keeps the
    newest version told for each package."""
    from services.notifications import notification_manager
    return await notification_manager.tell_admins_once(
        WAITS_TOLD, [(name, _told_key(name, version), line) for name, version, line in items],
        title=WAITS_TITLE, source="mcp", source_id="skill-waits")


#: The install's line for a skill the bound on an always-loaded skill changed.
LOADS_WHEN_NEEDED = "{skill} loads when needed: it is longer than a skill that loads in every chat may be."


def _bound_notes(data: dict, installed) -> list[str]:
    """A line for each skill the package marks to load in every chat that
    the parser made load when needed (``mcp_manifest_parse._bounded_loading``)."""
    if installed is None:
        return []
    now = {sk.id: sk.loading for sk in installed.skills}
    return [LOADS_WHEN_NEEDED.format(skill=sk.get("id")) for sk in data.get("skills") or []
            if sk.get("loading") == "always" and now.get(sk.get("id")) == "on_demand"]


def _check_collisions(data: dict) -> None:
    """Flat-namespace guards: package name + every skill id."""
    name = data["name"]
    existing = mcp_registry.get_manifest(name)
    if existing is not None and existing.category != "skill":
        raise HTTPException(
            409,
            f"The name {name!r} is already an installed {existing.category} MCP. "
            "Skill packages and MCPs share one list of names",
        )
    for sk in data.get("skills") or []:
        provider = mcp_registry.find_skill_provider(sk["id"])
        if provider is not None and provider.name != name:
            raise HTTPException(
                409,
                f"Skill id {sk['id']!r} is already provided by {provider.name!r}",
            )


def _scrub_package_skills(data: dict, pkg_root: Path) -> None:
    """Frontmatter-scrub every declared skill file in place."""
    from services.mcp.skill_format import scrub_frontmatter
    for sk in data.get("skills") or []:
        f = pkg_root / sk["file"]
        f.write_text(scrub_frontmatter(f.read_text(), origin=str(f)))


async def install_skill_package_from_extracted(
    pkg_root: Path, *, progress_cb: ProgressCb = None, unattended: bool = False,
) -> dict:
    """Install or update a skill package from an extracted folder.

    ``unattended`` (the weekly job, and a manager's update of an agent): an
    update that changes more than the package's skills' text, or makes one
    of its skills load in every chat, raises ``WaitsForAdmin`` before any
    file is touched."""
    manifest_path = pkg_root / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(400, "The skill package holds no manifest.json.")
    try:
        data = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"The skill package's manifest.json cannot be read: {e}") from e
    if not isinstance(data, dict):
        raise HTTPException(400, "The skill package's manifest.json must hold a JSON object.")

    errors = _validate_skill_package(data, pkg_root)
    if errors:
        raise HTTPException(400, f"Invalid skill package: {'; '.join(errors)}")
    _check_collisions(data)
    if _ships_a_preserved_folder(pkg_root):
        raise HTTPException(400, PRESERVED_FOLDER.format(label=data.get("label") or data["name"]))
    if unattended:
        installed = mcp_registry.get_manifest(data["name"])
        if installed is not None:
            old = _installed_manifest(installed)
            reason = await asyncio.to_thread(text_only_change, installed.mcp_dir, pkg_root, old, data)
            if reason is None and becomes_always_loaded(old, data):
                reason = LOADS_EVERYWHERE
            if reason is not None:
                raise WaitsForAdmin(data["name"], str(data.get("version") or ""), reason)

    await _emit(progress_cb, "validate", 30, "Package validated")
    await asyncio.to_thread(_scrub_package_skills, data, pkg_root)

    name = data["name"]
    version = data.get("version", "unknown")
    target_parent = config.MCPS_DIR / "skills"
    target_parent.mkdir(parents=True, exist_ok=True)

    existing = mcp_registry.get_manifest(name)
    is_update = existing is not None
    old_version = existing.version if existing else None
    prior_enabled = await _existing_enabled_state(name) if is_update else None
    folder_name = cast("_mt.McpManifest", existing).mcp_dir.name if is_update else name
    target_dir = target_parent / folder_name

    await _emit(progress_cb, "install", 60, "Applying package files")
    # The file step strips an existing folder (an installed package's or a
    # leftover one) to its preserved items: back it up so a failure restores it.
    backup_dir: Path | None = None
    if target_dir.exists():
        backup_dir = target_dir.with_suffix(".bak")
    try:
        await asyncio.to_thread(
            _apply_extracted_files, pkg_root, target_dir, is_update, backup_dir,
        )
        await mcp_registry.rescan()
        if is_update and prior_enabled is not None:
            await asyncio.to_thread(mcp_store.set_mcp_enabled, name, prior_enabled)
        else:
            # Fresh install → platform-enabled, like an explicit MCP install;
            # per-agent enablement stays a manager decision (Skills tab).
            await asyncio.to_thread(mcp_store.set_mcp_enabled, name, True)
    except BackupFailed:
        raise  # nothing of the folder was replaced: there is nothing to roll back
    except Exception:
        if backup_dir is not None and backup_dir.exists():
            await asyncio.to_thread(
                _rollback_extracted_files, target_dir, backup_dir,
            )
            await mcp_registry.rescan()
        raise
    finally:
        if backup_dir is not None and backup_dir.exists():
            await asyncio.to_thread(shutil.rmtree, backup_dir, True)

    await _emit(progress_cb, "done", 100, "Installed")
    has_scripts = package_has_scripts(target_dir)
    notes = _bound_notes(data, mcp_registry.get_manifest(name))
    logger.info("skill package %s %s (%s -> %s%s)",
                name, "updated" if is_update else "installed",
                old_version, version,
                ", bundles scripts" if has_scripts else "")
    return {
        "status": "updated" if is_update else "installed",
        "name": name,
        "version": version,
        "old_version": old_version,
        "kind": "skill",
        "has_scripts": has_scripts,
        "notes": notes,
    }


def _bare_skill_problems(fm: dict) -> list[str]:
    """The skill schema's findings on a bare folder's ``name`` and
    ``description`` (the two rules a bare folder is held to)."""
    from storage import catalog_schema
    try:
        schema = catalog_schema.load_schema(catalog_schema.SKILL_SCHEMA)
    except (OSError, ValueError) as exc:
        logger.exception("The skill schema could not be read")
        raise HTTPException(
            500, "This OtoDock cannot read its own skill rules. The server log has the details.",
        ) from exc
    named = {k: fm[k] for k in ("name", "description") if k in fm}
    return catalog_schema.skill_problems(named, schema, "SKILL.md front matter")


async def install_bare_skill_folder(
    skill_root: Path, *, progress_cb: ProgressCb = None,
) -> dict:
    """Install a spec-standard BARE skill folder (SKILL.md at its root, no
    package manifest) by synthesizing the package around it.

    SKILL.md IS the manifest per the Agent Skills spec — its frontmatter
    ``name`` + ``description`` are authoritative (a zip's wrapping folder
    name is not trusted), held to the skill schema's rules for the two
    (``mcps/skill.schema.json``; the other keys stay as lenient as the
    package path is, the scrub keeps what it keeps). The folder is restaged
    into the package layout (``manifest.json`` + ``skills/<name>/…``) and
    handed to the normal installer, which validates, collision-checks, and
    scrubs as usual.
    """
    from services.mcp.skill_format import FrontMatterError, load_frontmatter

    skill_md = skill_root / "SKILL.md"
    if not skill_md.is_file():
        raise HTTPException(400, "SKILL.md not found in skill folder")
    try:
        fm = load_frontmatter(skill_md.read_text())
    except FrontMatterError as exc:
        raise HTTPException(400, f"SKILL.md front matter is {exc}") from exc
    if fm is None:
        raise HTTPException(
            400, "SKILL.md has no front matter: it must open with a --- block "
                 "that carries name and description")
    problems = _bare_skill_problems(fm)
    if problems:
        raise HTTPException(400, f"Invalid SKILL.md: {'; '.join(problems)}")
    name = str(fm["name"])
    description = str(fm["description"]).strip()

    meta = fm.get("metadata") or {}
    version = (str(meta.get("version") or "").strip()
               if isinstance(meta, dict) else "")
    manifest = {
        "name": name,
        "label": name.replace("-", " ").title(),
        "description": description,
        "version": version or "1.0.0",
        "category": "skill",
        "server": {"runtime": "none", "transport": "none"},
        "skills": [{
            "id": name,
            "loading": "on_demand",
            "file": f"skills/{name}/SKILL.md",
            "description": description,
        }],
    }
    stage = Path(tempfile.mkdtemp(prefix="skill-bare-install-"))
    try:
        pkg_root = stage / name
        target = pkg_root / "skills" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # symlinks can't survive zipfile extraction (they land as regular
        # files), and the materializer refuses them anyway — plain copy.
        await asyncio.to_thread(
            shutil.copytree, skill_root, target, symlinks=False)
        (pkg_root / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n")
        return await install_skill_package_from_extracted(
            pkg_root, progress_cb=progress_cb)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


async def install_skill_package_from_catalog(
    name: str, *, progress_cb: ProgressCb = None, unattended: bool = False,
) -> dict:
    """Download one package from ``OtoDock/community-skills`` and install it."""
    if not _is_safe_name(name):
        raise HTTPException(400, f"Invalid skill package name: {name!r}")

    from services.community import community_catalog
    await _emit(progress_cb, "fetch", 5, "Downloading from skills catalog")
    tmp = Path(tempfile.mkdtemp(prefix="skill-catalog-install-"))
    try:
        pkg_root, entry = await checked_folder("skills", name, tmp)
        if pkg_root is None:
            raise HTTPException(
                404,
                f"Skill package '{name}' not found in the skills catalog "
                "tarball. The catalog may have been updated since the last "
                "list refresh.",
            )
        if entry is not None:
            community_catalog.require_platform_compat(name, entry.get("platform_min_version"))
        return await install_skill_package_from_extracted(
            pkg_root, progress_cb=progress_cb, unattended=unattended,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
