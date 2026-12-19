"""The installer's rules for an incoming MCP folder, checked before anything of it is read
(``package_check`` applies them too): no shipped trees (a repository, a dependency tree),
no package-manager files, a compose file the platform may run, a valid manifest, and a
catalog git source pinned to a commit."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import HTTPException

from core.config import deployment
from services.community.mcp_source_identity import _git_identity, git_ref_is_commit
from services.mcp import (
    mcp_manifest_parse as _mmp,
    mcp_manifest_types as _mt,
    mcp_registry,
)

# An incoming folder (catalog tarball or admin archive) is source content
# only: a repository, a dependency tree or a package-manager configuration
# inside it would steer or execute the install. The directories are refused
# at any depth; the root-level lock and config files are dropped (each
# machine that builds the tool resolves its own).
_REFUSED_INCOMING_DIRS = frozenset({".git", "node_modules", "venv"})


_DROPPED_INCOMING_FILES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    ".npmrc", "uv.toml", "pip.conf",
})


def _refuse_shipped_trees(mcp_root: Path) -> None:
    """400 when the incoming folder carries a repository or a dependency
    tree at any depth (a ``.git`` file counts: it points git at one)."""
    found = sorted(
        str(p.relative_to(mcp_root)) for p in mcp_root.rglob("*")
        if p.name in _REFUSED_INCOMING_DIRS
    )
    if found:
        raise HTTPException(
            400,
            "MCP archive must not contain a repository or a dependency tree "
            f"(.git, node_modules, venv). Found: {found}. The platform "
            "installs dependencies itself from `server.source`.",
        )


def _drop_package_manager_files(mcp_root: Path) -> None:
    for name in _DROPPED_INCOMING_FILES:
        p = mcp_root / name
        if p.is_file() or p.is_symlink():
            p.unlink()


def _check_incoming_tree(mcp_root: Path) -> dict:
    """The incoming folder's checks, then its parsed ``manifest.json``.

    Synchronous (it walks the whole incoming tree): run via
    ``asyncio.to_thread``. Raises ``HTTPException`` 400 on a shipped ``.env``,
    repository or dependency tree, a missing manifest or invalid JSON.
    """
    # `.env` files in the install archive have caused every credential leak
    # in the historical audit. Reject them: the platform generates Docker
    # MCP `.env` from manifest declarations, stdio MCPs receive env from the
    # session, and per-user/per-instance credentials live in the DB.
    env_files = [p for p in mcp_root.rglob(".env") if p.is_file()]
    if env_files:
        rel = sorted(str(p.relative_to(mcp_root)) for p in env_files)
        raise HTTPException(
            400,
            "MCP archive must not contain `.env` files. Found: "
            f"{rel}. Use `manifest.json` env declarations + DB credentials/"
            "instances layer for sensitive values. See "
            "https://github.com/OtoDock/community-mcps/blob/main/CONTRIBUTING.md "
            "for the env contract.",
        )
    _refuse_shipped_trees(mcp_root)
    _drop_package_manager_files(mcp_root)

    manifest_path = mcp_root / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(400, "manifest.json not found in MCP folder")
    try:
        manifest_data = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid manifest.json: {e}") from e
    if not isinstance(manifest_data, dict):
        raise HTTPException(400, "manifest.json must hold an object")

    # A catalog Python MCP installs from its ``server.source``, wheels only.
    # A requirements file in its folder would be built outside that rule (by
    # the startup venv bootstrap or a satellite's runtime reconcile), so it
    # never lands. A Docker MCP keeps its own: the image build reads it.
    server = manifest_data.get("server")
    if isinstance(server, dict) and server.get("runtime") == _mt.RUNTIME_PYTHON:
        req = mcp_root / "requirements.txt"
        if req.is_file() or req.is_symlink():
            req.unlink()
    return manifest_data


def _check_incoming_compose(mcp_root: Path, mcp_name: str) -> None:
    """The compose refusals, judged on the incoming folder so a refused
    compose never replaces an installed version: the Docker-Compose mode's
    rewrite, or elsewhere the rule that the container gets neither the
    tool's own folder nor its compose file nor its ``.env``
    (``compose_own_folder.check_own_folder``, with the tool's own values,
    which its ``.env`` gets at its start). Synchronous: run via
    ``asyncio.to_thread``."""
    from core.config import deployment
    from services.containers import compose_own_folder
    from services.mcp import compose_rewrite, docker_manager
    try:
        incoming = _mmp._parse_manifest(mcp_root / "manifest.json")
        if not deployment.in_docker_compose():
            if incoming is not None:
                compose_own_folder.check_own_folder(incoming, declared=docker_manager.declared_env(incoming))
            return
        if incoming is None:
            raise ValueError("manifest.json could not be read")
        compose_rewrite.check_pull_compose(incoming)
    except ValueError as exc:
        if not deployment.in_docker_compose():
            raise HTTPException(400, str(exc)) from exc
        raise HTTPException(
            400, f"'{mcp_name}' cannot be installed in Docker-Compose mode: {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Manifest validation — same rules as the zip-upload path used to enforce
# locally. Moved here so both flows share one source of truth.
# ---------------------------------------------------------------------------

def _validate_manifest(data: dict) -> list[str]:
    """Return a list of human-readable validation errors; empty = valid.

    Shape defects are errors too, never exceptions: this runs on catalog
    content and on admin uploads, and a 500 would hide the reason.
    """
    errors: list[str] = _mmp.sessions_folder_errors(data) + _mmp.sandbox_mount_errors(data)
    for key in ("name", "label", "description", "version", "category", "server"):
        if key not in data:
            errors.append(f"Missing required field: {key}")
    cat = data.get("category", "")
    if "server" in data:
        s = data["server"]
        if not isinstance(s, dict):
            errors.append("server must be an object")
            s = {}
        source = s.get("source", "")
        if not isinstance(source, str):
            errors.append("server.source must be a string")
            source = ""
        if source.startswith("git+") and _git_identity(source) is None:
            errors.append(
                "server.source must name one repository: an invalid port or more "
                "than one subdirectory"
            )
        compose_file = s.get("docker_compose")
        if compose_file not in (None, ""):
            compose_error = _mmp.skill_file_error(compose_file)
            if compose_error is not None:
                errors.append(
                    f"server.docker_compose {compose_file!r} must be a relative "
                    f"path inside the MCP folder ({compose_error})"
                )
        if source.startswith("remote:"):
            # Vendor-hosted MCP (linear/slack/zoom …) — nothing runs locally,
            # so no runtime/command; the connection needs a URL and a
            # non-stdio transport instead.
            if not s.get("url_template"):
                errors.append("Missing server.url_template (remote MCP)")
            if s.get("transport", "stdio") == "stdio":
                errors.append("Remote MCPs must declare a non-stdio transport")
        elif s:
            if "runtime" not in s:
                errors.append("Missing server.runtime")
            rt = _mt.runtime_of(s.get("runtime"))
            if rt is not None and rt.installed:
                if "command" not in s:
                    errors.append("Missing server.command")
                # A community folder is installed from its package source;
                # without one, its bundled requirements would be built at
                # the next proxy start, outside the catalog's install path.
                if not source and cat == "community":
                    errors.append(
                        "Missing server.source (a community MCP whose runtime "
                        "installs on the host must name its package)"
                    )
            source_build = s.get("source_build", [])
            if source_build is None:
                source_build = []
            if not isinstance(source_build, list) or not all(
                isinstance(e, str) and _mmp.SOURCE_BUILD_RE.fullmatch(e) for e in source_build
            ):
                errors.append("server.source_build must be a list of package names")
        if bool(s.get("proxy_callbacks")) and not _runs_on_the_platform(s, source):
            errors.append(
                "server.proxy_callbacks is only for a Docker tool the platform runs at "
                "http://${docker_mcp_host}:${port}, so remove it from this package"
            )
    creds = data.get("credentials")
    oauth = creds.get("oauth") if isinstance(creds, dict) else None
    if isinstance(oauth, dict):
        # One provider id, one way of issuing tokens: judged against the
        # installed manifests (the parser sees one manifest at a time).
        conflict = mcp_registry.authorization_server_conflict(
            str(data.get("name", "")), oauth,
        )
        if conflict:
            errors.append(f"credentials.oauth: {conflict}")
    skills = data.get("skills", [])
    if skills is None:
        skills = []
    if not isinstance(skills, list):
        errors.append("skills must be a list")
        skills = []
    for sk in skills:
        if not isinstance(sk, dict):
            errors.append(f"skill entry {sk!r} must be an object")
            continue
        sid = sk.get("id")
        if not isinstance(sid, str) or not sid:
            errors.append(f"skill entry {sk!r} is missing a string id")
            continue
        file_error = _mmp.skill_file_error(sk.get("file"))
        if file_error is not None:
            errors.append(
                f"skill {sid}: file {sk.get('file')!r} must be a relative path "
                f"inside the MCP folder ({file_error})"
            )
        audience_error = _mmp.skill_audience_error(sk.get("audience", ""))
        if audience_error is not None:
            errors.append(f"skill {sid}: audience {audience_error}")
    replaces = data.get("replaces", [])
    if replaces is None:
        replaces = []
    if not isinstance(replaces, list):
        errors.append("replaces must be a list")
    else:
        for entry in replaces:
            entry_error = _mmp.replaces_entry_error(entry)
            if entry_error is not None:
                errors.append(f"replaces entry {entry!r} {entry_error}")
    name = data.get("name", "")
    if name and not all(c.isalnum() or c in "-_" for c in name):
        errors.append(f"Invalid name '{name}' — use alphanumeric, dash, underscore only")
    elif isinstance(name, str) and name and deployment.address_like(name):
        errors.append(f"Invalid name '{name}': it reads as a network address. "
                      "Use a name with letters that is not localhost.")
    if cat and cat not in ("core", "custom", "community"):
        errors.append(f"Invalid category '{cat}' — must be core, custom, or community")
    errors.extend(_mt.own_settings(data, _installed_raw()).refusals)
    return errors


# The address of a Docker tool the platform runs: a scheme, then the tool's
# own host word or a loopback name, then at most a port (digits or
# ``${port}``), then a path or the end, so no login stands before another
# host. The schema's copy of the rule reads the same pattern.
_PLATFORM_ADDRESS = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://(?:\$\{docker_mcp_host\}|localhost|127\.0\.0\.1|\[::1\])"
    r"(?::(?:[0-9]+|\$\{port\}))?(?:/|$)")


def _runs_on_the_platform(server: dict, source: str) -> bool:
    """``server`` declares a Docker tool the platform runs: a container
    runtime, no remote source, and an address on the platform's own host
    (``_PLATFORM_ADDRESS``), the entries the gateway's door fronts
    (``mcp_server_resolve._door_kind``). Only such a tool's calls get a
    callback token, which the door adds to each one."""
    runtime = server.get("runtime")
    rt = _mt.runtime_of(runtime) if isinstance(runtime, str) else None
    if rt is None or not rt.container or source.startswith("remote:"):
        return False
    return _PLATFORM_ADDRESS.match(str(server.get("url_template") or "")) is not None


def _installed_raw() -> list[dict]:
    """The installed packages' raw manifests, read from their folders: a
    package's tokens may read another tool's setting by name."""
    from services.community import mcp_source_swap
    raws = (mcp_source_swap._read_manifest(m.mcp_dir) for m in mcp_registry.get_all_manifests().values())
    return [raw for raw in raws if raw is not None]


def _taken_key(manifest_data: dict) -> str:
    """The name a session's setup knows the incoming tool by (its
    ``server_name``, else its name) and its own name each name one tool
    alone: the one of them that another installed tool goes by already,
    else "". A session's tool folders are found by that key
    (``mcp_manifest_store.get_manifest_by_config_key``)."""
    name = str(manifest_data.get("name") or "")
    key = str(manifest_data.get("server_name") or name)
    for other in mcp_registry.get_all_manifests().values():
        if other.name == name:
            continue
        theirs = {other.name, other.server_name or other.name}
        for mine in dict.fromkeys((key, name)):
            if mine and mine in theirs:
                return mine
    return ""


def _vet_incoming(mcp_root: Path, manifest_data: dict, from_catalog: bool) -> None:
    """The manifest's validation and its skill files, before anything is
    read from it (raises 400)."""
    errors = _validate_manifest(manifest_data)
    taken = _taken_key(manifest_data) if isinstance(manifest_data, dict) else ""
    if taken:
        errors.append(f"another installed tool already goes by the name {taken!r}")
    incoming_source = (manifest_data.get("server") or {}).get("source") \
        if isinstance(manifest_data.get("server"), dict) else ""
    if from_catalog and isinstance(incoming_source, str) and incoming_source.startswith("git+") \
            and not git_ref_is_commit(incoming_source):
        errors.append(
            "a catalog git+ source must pin a full 40-character commit (a tag or a "
            "branch can move upstream without the catalog changing)",
        )
    if errors:
        raise HTTPException(400, f"Invalid manifest: {'; '.join(errors)}")
    # The lexical rule passed above; the file must also exist inside THIS
    # folder as a regular file (a link is judged by its target).
    for sk in manifest_data.get("skills") or []:
        if _mmp.resolve_skill_file(mcp_root, sk["file"]) is None:
            raise HTTPException(
                400,
                f"Invalid manifest: skill {sk['id']}: file {sk['file']!r} is "
                "not a regular file inside the MCP folder",
            )
