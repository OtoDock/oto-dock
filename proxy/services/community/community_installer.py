"""Install MCPs from the community catalog.

Two entry points:

- :func:`install_from_catalog` — fetch one MCP folder from
  ``OtoDock/community-mcps`` GitHub tarball and install it. Used by the
  admin Browse Community → Install flow and, transitively, by
  the manager-request → admin-approve flow.
- :func:`install_from_extracted_folder` — shared install pipeline. Takes
  a folder with a ``manifest.json`` and runs: validate → copy/replace →
  ``mcp_installer.install_mcp`` (npm/pip/docker) → rollback on failure →
  refresh registry. Reused by the zip-upload endpoint
  (``POST /v1/admin/mcps/install``) so both code paths share the same
  rollback + .env-regen + manifest-rescan logic.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import tempfile
from pathlib import Path

import psycopg
from fastapi import HTTPException

import config
from services.community.mcp_approval_effects import (
    _ensure_agent_authorized_for_instance_mcp,
    _existing_enabled_state,
    ensure_enabled_and_running,
)
from services.community.mcp_catalog_fetch import (  # noqa: F401
    CATALOG_TARBALL_URL,
    TARBALL_FETCH_TIMEOUT_SECONDS,
    _is_safe_name,
    checked_folder,
)
from services.community.mcp_folder_swap import (  # noqa: F401
    _COPY_ADVICE,
    _PRESERVE_DIRS,
    FAILED_SUFFIX,
    BackupFailed,
    _apply_extracted_files,
    _copy_failure,
    _drop_backup,
    _remnant_owner,
    _roll_back,
    _rollback_extracted_files,
    sweep_failed_asides,
)
from services.community.mcp_install_rules import (  # noqa: F401
    _DROPPED_INCOMING_FILES,
    _REFUSED_INCOMING_DIRS,
    _check_incoming_compose,
    _check_incoming_tree,
    _refuse_shipped_trees,
    _validate_manifest,
    _vet_incoming,
)
from services.community.mcp_request_notices import (  # noqa: F401
    _format_requester,
    _maybe_notify_batch_complete,
    _notify_request_approved,
    _notify_request_failed,
    _notify_request_rejected,
    notify_batch_created,
    notify_request_created,
)
from services.community.mcp_source_identity import (  # noqa: F401
    _image_repository,
    _refuse_source_change,
    git_ref_is_commit,
    source_display,
    source_identity,
)
from services.mcp import (
    mcp_installer,
    mcp_manifest_parse as _mmp,
    mcp_manifest_store,
    mcp_manifest_types as _mt,
    mcp_registry,
    tool_envs,
)

logger = logging.getLogger("otodock.community-installer")


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

# Job-level progress callback: receives ``{phase, pct, message}`` dicts. Reuses
# mcp_installer's permissive shape (sync or async callable, or None). The admin
# catalog-install background task passes a closure that writes to
# ``core.credentials.catalog_install_registry``; every other caller passes ``None`` and is
# unaffected.
ProgressCb = mcp_installer.ProgressCb


async def _emit(progress_cb: ProgressCb, phase: str, pct: int, message: str) -> None:
    """Forward one job-level progress event to ``progress_cb``. Never raises —
    a bad progress sink must not fail an install."""
    if progress_cb is None:
        return
    try:
        r = progress_cb({"phase": phase, "pct": pct, "message": message})
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        logger.exception("install progress_cb raised")


# ---------------------------------------------------------------------------
# Folder install — shared between zip-upload and tarball-fetch
# ---------------------------------------------------------------------------

async def install_from_extracted_folder(
    mcp_root: Path, *, progress_cb: ProgressCb = None, install_version: str | None = None,
    accepted_source: tuple[str, str] | None = None, accepted_manifest_hash: str = "",
    from_catalog: bool = False,
) -> dict:
    """Install or update an MCP from an already-extracted folder.

    The folder must contain a ``manifest.json`` at its root. Subdirectories
    listed in ``_PRESERVE_DIRS`` are kept across updates so a re-install
    doesn't blow away per-instance state (a tool a machine builds keeps no
    ``node_modules`` or ``venv`` here: the machine holds its environment). A
    folder present with no registry entry (a remnant) is backed up and
    replaced the same way and restored on failure; one that holds another MCP
    is refused (409) before any file moves.

    ``progress_cb`` (optional) receives job-level ``{phase, pct, message}``
    events through the install — used by the async admin-install background job
    to drive the dashboard progress bar. Default ``None`` leaves the zip-upload
    endpoint and any other caller unchanged.

    ``install_version`` (optional) pins the exact node/python version to install
    (the update path resolves the bounded target and passes it here). When
    unset, a fresh install resolves the catalog ``server.version_constraint`` (if
    any) to the latest in-bound version, installs an already-pinned ``source``
    verbatim, or installs the bare latest. Ignored for docker/git+.

    ``accepted_source`` (the admin's switch, ``mcp_source_swap.switch``) lets
    the incoming folder change the installed source identity to exactly that
    pair, and ``accepted_manifest_hash`` pins the catalog manifest the admin
    saw: a folder whose manifest hashes differently is refused (409) before
    any file moves. A switch drops ``node_modules`` and ``venv`` after the
    backup and stops a container the incoming runtime no longer has.

    ``from_catalog`` (the catalog install, ``install_from_catalog``) adds the
    catalog's rule: a ``git+`` source pins a full commit (an admin's own ZIP
    may pin a tag or a branch; it is their code by their choice).

    Raises ``HTTPException`` on validation or install failure. Returns a
    dict matching the existing zip-upload endpoint's response shape so the
    frontend can reuse its install-result UI, plus ``container_started``
    (the auto-start's outcome for a container runtime, ``None`` otherwise).
    """
    manifest_data = await asyncio.to_thread(_check_incoming_tree, mcp_root)

    _vet_incoming(mcp_root, manifest_data, from_catalog)
    compose_file = manifest_data["server"].get("docker_compose") or ""
    rt = _mt.runtime_of(manifest_data["server"].get("runtime"))
    if rt is not None and rt.container and compose_file:
        if _mmp.resolve_skill_file(mcp_root, compose_file) is None:
            raise HTTPException(
                400,
                f"The tool's server.docker_compose, {compose_file!r}, is "
                "not a regular file inside its folder",
            )

    mcp_name = manifest_data["name"]
    category = manifest_data["category"]
    runtime = manifest_data["server"].get("runtime", "")  # absent on remote MCPs
    source = manifest_data["server"].get("source", "")
    version = manifest_data.get("version", "unknown")

    if category != "community":
        raise HTTPException(
            400,
            "Only community MCPs install this way. Core and custom MCPs "
            "ship with OtoDock, and skill packages install from the skills "
            "catalog.",
        )

    target_parent = config.MCPS_DIR / category
    target_parent.mkdir(parents=True, exist_ok=True)

    existing = mcp_registry.get_manifest(mcp_name)
    is_update = existing is not None
    # Flat-namespace guards (mirrored in skills_installer): an MCP whose name
    # is an installed SKILL PACKAGE, or whose skills[] ids collide with
    # another provider's, is rejected up front — the registry scan would
    # otherwise warn-and-shadow nondeterministically.
    if existing is not None and existing.category == "skill":
        raise HTTPException(
            409,
            f"The name {mcp_name!r} is already an installed skill package. "
            "MCPs and skill packages share one list of names",
        )
    switching = _guard_existing(
        mcp_name, existing, manifest_data, accepted_source, accepted_manifest_hash)
    # A tool the start could not read is installed again over its own
    # folder, its switch kept, as an update would be (``tool_envs``).
    left_folder = "" if is_update else tool_envs.left_out_folder(mcp_name)
    keeps = is_update or bool(left_folder)
    for _sk in manifest_data.get("skills") or []:
        _provider = mcp_registry.find_skill_provider(_sk.get("id", ""))
        if _provider is not None and _provider.name != mcp_name:
            raise HTTPException(
                409,
                f"Skill id {_sk.get('id')!r} is already provided by "
                f"{_provider.name!r}",
            )
    if rt is not None and rt.container:
        await asyncio.to_thread(_check_incoming_compose, mcp_root, mcp_name)
    stopped_container, old_version, prior_enabled, target_dir = await _place_folder(
        mcp_name, existing, is_update, switching, rt, target_parent, left_folder)
    backup_dir, install_log, resolved_version, container_started, built_on = await _install_files(
        mcp_root, target_dir, is_update, switching, source, runtime, manifest_data,
        install_version, progress_cb, mcp_name, stopped_container, prior_enabled)
    version = await _pin_built(source, resolved_version, target_dir, mcp_name, version)
    # A first install's scan makes the tool's state row. A tool the registry lost has one already.
    makes_row = not is_update and await _existing_enabled_state(mcp_name) is None
    try:
        container_started = await _register_and_start(
            mcp_name, keeps, prior_enabled, progress_cb, container_started)
    except BaseException:
        # A step after the build failed, and the machine already holds the
        # new version: the folder comes back as it was, the registry reads it
        # again, and the machine is sent what the platform holds.
        await _roll_back(target_dir, backup_dir)
        with contextlib.suppress(Exception):
            await mcp_registry.rescan()
        if makes_row:
            from services.mcp import mcp_sync
            await mcp_sync.forget_never_installed(mcp_name)
        await _restart_stopped(stopped_container, prior_enabled, mcp_name)
        _send_back(built_on)
        raise
    await _drop_backup(backup_dir, target_dir)
    from services.community import manifest_hosts
    to_confirm = await asyncio.to_thread(manifest_hosts.after_install, mcp_name, from_catalog=from_catalog)
    from services.remote import tools_ahead
    tools_ahead.after_tool_change(mcp_name, update=keeps)  # the machines that get it now
    await _emit(progress_cb, "finalize", 95, "Finalizing")
    return {
        "status": "updated" if is_update else "installed",
        "name": mcp_name,
        "version": version,
        "old_version": old_version,
        "runtime": runtime,
        "install_log": install_log,
        "container_started": container_started,
        # The hosts the MCP sends a sign-in to that wait for an admin's Allow.
        **({"hosts_to_confirm": to_confirm} if to_confirm else {}),
    }


def _guard_existing(mcp_name: str, existing, manifest_data: dict,
                    accepted_source: tuple[str, str] | None, accepted_manifest_hash: str) -> bool:
    """An installed MCP of the same name: a shipped one refuses (409), a
    source change needs the admin's switch, and the switch must still see
    the manifest the admin saw. Answers whether this install is that switch."""
    if existing is not None and existing.category != "community":
        raise HTTPException(
            409,
            f"Name {mcp_name!r} is already a {existing.category} MCP shipped "
            "with the platform",
        )
    if existing is not None:
        _refuse_source_change(
            mcp_name, existing.server, manifest_data["server"], accepted=accepted_source,
        )
    switching = accepted_source is not None and existing is not None
    if switching and accepted_manifest_hash:
        from services.community import community_catalog
        if community_catalog.normalized_manifest_hash(manifest_data) != accepted_manifest_hash:
            raise HTTPException(
                409,
                f"The catalog entry of `{mcp_name}` changed since the check. Run "
                "Check updates and look at the change again.",
            )
    return switching


async def _place_folder(mcp_name: str, existing, is_update: bool, switching: bool, rt,
                        target_parent: Path, left_folder: str = ""):
    """Stop the container a switch away from a container runtime leaves, read
    the prior version and enabled state, and name the target folder (a
    folder that holds another MCP refuses, 409). Answers
    ``(stopped_container, old_version, prior_enabled, target_dir)``."""
    # A switch away from a container runtime stops the container now, while
    # its compose file is still in place; a container-to-container switch is
    # replaced by the force-recreate start below. Nothing is torn down before
    # the gate above has passed.
    stopped_container = None
    if switching and _mt.is_container(existing.server) and not (rt is not None and rt.container):
        from services.mcp import docker_manager
        await asyncio.to_thread(docker_manager.stop_container, existing)
        stopped_container = existing
    old_version = existing.version if existing else None
    # Snapshot the prior enabled state. On update we'll restore it post-scan;
    # on new install we'll force enabled=True so the admin doesn't have to
    # flip the platform-enable toggle after an explicit "install" action.
    prior_enabled = await _existing_enabled_state(mcp_name) if is_update or left_folder else None

    folder_name = existing.mcp_dir.name if is_update else left_folder or re.sub(
        r"[^a-zA-Z0-9_-]", "-", mcp_name,
    )
    if rt is not None and not rt.container:
        # A machine keeps a tool under its folder's name, by its own rule
        # for one. A new tool's name is its folder. A tool installed before
        # the rule keeps its folder, which then has to pass alone.
        from services.remote import machine_tools
        if not machine_tools.safe_key(folder_name) or (not is_update and not left_folder
                                                       and folder_name != mcp_name):
            raise HTTPException(
                400,
                f"The name {mcp_name!r} cannot be used for this tool. Use letters, digits, dashes and "
                "underscores, begin with a letter or a digit, and use 64 characters at most.",
            )
    target_dir = target_parent / folder_name
    if not is_update and target_dir.exists():
        # A folder with no registry entry for this name is replaced like an
        # update below; one that belongs to another MCP is never touched.
        owner = await asyncio.to_thread(_remnant_owner, target_dir, mcp_name)
        if owner:
            raise HTTPException(
                409,
                f"The folder {target_dir.name!r} already holds the MCP {owner!r}. "
                "Uninstall it first, or install this MCP under another name.",
            )
    return stopped_container, old_version, prior_enabled, target_dir


async def _restart_stopped(stopped_container, prior_enabled: bool | None, mcp_name: str) -> None:
    """After a rollback the old compose file is back: the container a switch
    stopped is started again, best effort, unless the MCP was disabled and
    its container down on purpose."""
    if stopped_container is None or prior_enabled is False:
        return
    from services.mcp import docker_manager
    try:
        await asyncio.to_thread(docker_manager.start_container, stopped_container)
    except Exception as exc:  # noqa: BLE001  # restarting the old container on a rollback that already failed
        logger.warning("Restart of %s after a failed switch failed: %s", mcp_name, exc)


async def _install_files(mcp_root: Path, target_dir: Path, is_update: bool, switching: bool,
                         source: str, runtime: str, manifest_data: dict,
                         install_version: str | None, progress_cb: ProgressCb, mcp_name: str,
                         stopped_container, prior_enabled: bool | None):
    """Copy the folder in (a sibling backup first when one exists) and run
    the package install; any failure rolls the folder back and restarts what
    a switch stopped. Answers ``(backup_dir, install_log, resolved_version,
    container_started, built_on)``, the last the machine that built."""
    # An existing folder (an update, or a remnant): take a sibling backup for
    # rollback, then replace only the non-preserved files. On a new folder:
    # just copy. All synchronous FS work runs off the event loop (this
    # function can run as a background install task), so a large
    # copytree/rmtree can't stall the loop.
    await _emit(progress_cb, "prepare", 15, "Preparing files")
    backup_dir: Path | None = None
    if target_dir.exists():  # noqa: ASYNC240  # a stat of the local MCP folder
        backup_dir = target_dir.with_suffix(mcp_manifest_store.BACKUP_SUFFIX)
    async def _undo_teardown() -> None:
        await _restart_stopped(stopped_container, prior_enabled, mcp_name)

    try:
        # The platform keeps no environment of a tool a machine builds: an old
        # one left beside new sources would be copied to a new compute volume
        # as if it were the new version's. The backup still restores it.
        await asyncio.to_thread(
            _apply_extracted_files, mcp_root, target_dir, is_update, backup_dir,
            drop_runtime_dirs=switching or runtime in _BUILT_RUNTIMES,
        )

        # The package install (npm, pip): the compute machine's, through the
        # one sync. A container runtime builds nothing here.
        install_log = ""
        install_ok = True
        resolved_version = ""
        built_on = ""
        container_started: bool | None = None
        # remote: MCPs are vendor-hosted — the folder copy above IS the install
        # (manifest registration only), so skip the package-install step.
        if source and not source.startswith("remote:"):
            # Effective install source for node/python. The catalog source is unpinned
            # (`npm:pkg` / `pypi:pkg`); pick the exact version to install:
            #   • install_version given (update path) → that version;
            #   • catalog declares a version_constraint (fresh install) → latest in-bound;
            #   • source already pinned (e.g. a zip upload `npm:pkg@1.0.0`) → as-is;
            #   • otherwise → bare source (install_mcp installs the latest).
            # docker/git+ are installed verbatim (constraint/install_version ignored).
            from services.mcp import mcp_updater
            parsed = mcp_installer.parse_source(source)
            effective_source = source
            if parsed and parsed.registry in ("npm", "pypi"):
                if install_version:
                    effective_source = parsed.pinned(install_version)
                elif not parsed.version:
                    constraint = manifest_data["server"].get("version_constraint", "") or ""
                    if constraint:
                        target = await mcp_updater.resolve_latest_in_bound(
                            parsed.registry, parsed.package, constraint,
                        )
                        if not target:
                            await _roll_back(target_dir, backup_dir)
                            await _undo_teardown()
                            raise HTTPException(
                                502,
                                f"No published {parsed.registry} version of "
                                f"'{parsed.package}' satisfies the catalog version "
                                f"constraint {constraint!r}.",
                            )
                        effective_source = parsed.pinned(target)

            # Map mcp_installer's intra-step pct (npm/venv/pip, 0-100) into the job's
            # 20-80 "installing dependencies" band. A no-op for docker — install_mcp
            # returns instantly there; the real docker work (pull/start) is below.
            async def _install_progress(ev: dict) -> None:
                sub = ev.get("pct") or 0
                mapped = 20 + int(sub * 0.6)
                await _emit(
                    progress_cb, "install", mapped,
                    ev.get("message") or ev.get("phase") or "Installing dependencies",
                )
            async def _waiting() -> None:
                await _emit(progress_cb, "wait", 18, "Waiting for the compute machine.")
            # The platform builds no tool: the compute machine builds this
            # folder and swaps it in only when the build succeeded.
            if runtime in _BUILT_RUNTIMES:
                from services.mcp import mcp_sync
                try:
                    built = await mcp_sync.build_on_machine(
                        mcp_name, target_dir, manifest_data, effective_source,
                        progress_cb=_install_progress, on_wait=_waiting)
                except mcp_sync.NoBuildMachine as exc:
                    await _roll_back(target_dir, backup_dir)
                    await _undo_teardown()
                    raise HTTPException(503, str(exc)) from None
                built_on = built.machine_id
                install_ok, install_log = built.ok, built.log
                if install_ok:
                    resolved_version, refusal = await _accepted_version(effective_source, built.resolved_version)
                    if refusal:
                        install_ok, install_log = False, refusal

        if not install_ok:
            await _roll_back(target_dir, backup_dir)
            await _undo_teardown()
            _send_back(built_on)   # a machine that swapped before the refusal
            raise HTTPException(
                500,
                f"The install failed and nothing was changed.\n\n{install_log}",
            )
    except HTTPException:
        raise
    except BackupFailed as exc:
        # Nothing of the folder was replaced: there is nothing to roll back.
        await _undo_teardown()
        raise HTTPException(500, "The install failed and nothing was changed.\n\n"
                                 f"OtoDock could not copy the installed tool first: {exc}. "
                                 f"{_COPY_ADVICE}") from exc
    except Exception as exc:
        # Anything the explicit paths above did not catch (a copy error, a
        # spawn failure): the folder and the container come back before the
        # error leaves, so a retry meets the install as it was.
        await _roll_back(target_dir, backup_dir)
        await _undo_teardown()
        if isinstance(exc, OSError):
            raise HTTPException(500, f"The install failed and nothing was changed.\n\n{_copy_failure(exc)}. "
                                     f"{_COPY_ADVICE}") from exc
        raise
    return backup_dir, install_log, resolved_version, container_started, built_on


#: The runtimes whose tool is a program built on a machine.
_BUILT_RUNTIMES = ("node", "python")


async def _accepted_version(source: str, resolved: str) -> tuple[str, str]:
    """``(version, refusal)`` for the version a compute machine's build read
    back: it is the one string the platform takes from that build into a
    manifest. A ``source`` pinned to one version must have built its pin.
    An unpinned one, or one pinned to a range, is taken as a plain version
    and, where the registry answers its version list, only when the list
    names it. A Node build with no version read back is refused, as the
    installer itself refuses it."""
    parsed = mcp_installer.parse_source(source) if source else None
    if parsed is None or parsed.registry not in ("npm", "pypi"):
        return "", ""
    # A pin that is no plain version (a range in an uploaded manifest) names
    # no one version to compare: the build is judged as an unpinned one's.
    if mcp_installer.plain_version(parsed.version):
        return ((resolved, "") if resolved == parsed.version else
                ("", f"The compute machine built version {resolved or 'unknown'} of {parsed.package}, "
                     f"not {parsed.version}."))
    if not resolved:
        return "", ("" if parsed.registry == "pypi" else
                    f"Could not read the installed version of {parsed.package}.")
    from services.mcp import mcp_updater
    listed = await (mcp_updater._all_npm_versions(parsed.package) if parsed.registry == "npm"
                    else mcp_updater._all_pypi_versions(parsed.package))
    if listed and resolved not in listed:
        return "", f"The registry lists no version {resolved} of {parsed.package}."
    return resolved, ""


def _send_back(machine_id: str) -> None:
    """The machine that built for an install that then failed here: an ahead
    run sends it what the platform holds again (the version before the
    update), or takes away a tool the platform never came to have."""
    if machine_id:
        from services.remote import tools_ahead
        tools_ahead.schedule(machine_id, tools_ahead.ENABLE_DELAY_S)


async def _pin_built(source: str, resolved_version: str, target_dir: Path,
                     mcp_name: str, version: str) -> str:
    """Pin the local manifest to the version the build read back, and
    answer the version to report."""
    # What the build left in the tool's hashed files, written here as the
    # machine that built wrote it (``mcp_pin.settle_built``): the manifest
    # pinned to the version the build read back (the catalog carries none for
    # an npm or PyPI source) and a Node tool's ``package.json``. Best effort:
    # the build already succeeded on the machine, so a write failure must not
    # fail the install. The next sync then reads the two hashes as different
    # and sends the machine the platform's folder.
    if resolved_version:
        try:
            from services.mcp import mcp_pin
            if await asyncio.to_thread(mcp_pin.settle_built, target_dir, source, resolved_version):
                version = resolved_version
        except (OSError, ValueError) as exc:
            logger.warning("Failed to pin local manifest for %s: %s", mcp_name, exc)
    # Never surface an empty version (unpinned catalog manifest reports "");
    # a readback miss leaves it unpinned but the UI should still show something.
    version = version or "latest"
    return version


async def _register_and_start(mcp_name: str, is_update: bool, prior_enabled: bool | None,
                              progress_cb: ProgressCb, container_started: bool | None):
    """Pick the new manifest up, restore or set its enabled state, default a
    relay-capable OAuth MCP to the hosted relay, and start a container
    runtime. Answers ``container_started``."""
    # Pick up the new manifest in the in-process registry (a worker thread,
    # under the rescan lock the admin routes share), then regenerate the
    # Docker .env so the container picks up current platform values without
    # waiting for a proxy restart or enable-toggle.
    await mcp_registry.rescan()

    # Auto-enable on new install. On update, restore whatever the admin had
    # previously chosen (scan_manifests defaults community→disabled, which
    # would silently re-disable an MCP that was already enabled); a tool with
    # no switch to restore (a left-out package that never had one) is
    # switched on as a new install. For Docker MCPs the .env regeneration
    # below also runs only when enabled, so order matters.
    from storage.mcp import mcp_store
    switched_on = prior_enabled if is_update and prior_enabled is not None else True
    await asyncio.to_thread(mcp_store.set_mcp_enabled, mcp_name, switched_on)

    refreshed = mcp_registry.get_manifest(mcp_name)

    # Default a relay-capable OAuth MCP to the OtoDock hosted relay so it works
    # out of the box. Relay-capable = the manifest declares a top-level
    # ``hosted.oauth_app`` that is available; if the relay is available it should
    # be the default (that is the whole point — no BYO OAuth app needed). We
    # persist the explicit ``_hosted_service_mode`` value rather than relying on
    # the manifest-``default_mode`` fallback (some read paths skip that fallback,
    # which is why a fresh install otherwise lands on self-managed). Only set it
    # when the admin hasn't already chosen a mode — so this never clobbers an
    # explicit choice and is a safe no-op on update.
    if (
        refreshed
        and refreshed.hosted
        and refreshed.hosted.oauth_app
        and refreshed.hosted.oauth_app.available
    ):
        existing_mode = await asyncio.to_thread(
            mcp_store.get_mcp_config_value, mcp_name, "_hosted_service_mode"
        )
        if existing_mode is None:
            await asyncio.to_thread(
                mcp_store.set_mcp_config_value, mcp_name, "_hosted_service_mode", "hosted"
            )
            logger.info("Defaulted relay-capable MCP %s to hosted OAuth", mcp_name)

    if refreshed and _mt.is_container(refreshed.server):
        try:
            from services.mcp import docker_manager
            await asyncio.to_thread(docker_manager._inject_mcp_env, refreshed)
        except (OSError, ValueError, psycopg.Error) as exc:
            logger.warning("Failed to populate .env after install for %s: %s", mcp_name, exc)
        # T2: write the pull-form rewrite now. Its refusals were already
        # judged on the incoming folder, before any file moved
        # (_check_incoming_compose); idempotent, a no-op on bare-metal T1.
        from services.containers import tool_network
        try:
            from services.mcp import compose_rewrite
            await asyncio.to_thread(compose_rewrite.ensure_pull_compose, refreshed)
        except tool_network.NotAnswered as exc:   # the start below asks Docker again
            logger.warning("Compose pre-rewrite skipped for %s: %s", mcp_name, exc)
        except ValueError as exc:
            raise HTTPException(
                400,
                f"'{mcp_name}' cannot be installed in Docker-Compose mode: {exc}",
            ) from exc
        except OSError as exc:
            logger.warning("Compose pre-rewrite skipped for %s: %s", mcp_name, exc)
        enabled_now = switched_on
        # Auto-start the container after install on T1 bare-metal AND T2
        # socket-proxy (an update's only start). start_container pulls (or
        # builds, T1 fallback) + brings it up, so the slow opaque fetch shows as
        # the "image" phase on both.
        if enabled_now:
            await _emit(
                progress_cb, "image", 40,
                "Fetching image — large images can take a few minutes…",
            )
            try:
                # On an UPDATE, force-recreate so the running container is
                # replaced; start_container refreshes the image either way (a
                # same-tag rebuild or moved tag wouldn't be re-pulled by a
                # plain recreate).
                started = await asyncio.to_thread(
                    docker_manager.start_container, refreshed,
                    force_recreate=is_update,
                )
                logger.info("Auto-start %s after install: ok=%s", mcp_name, started)
                container_started = bool(started)
            except Exception as exc:  # noqa: BLE001  # the install stands when its container start fails, admin restarts it
                logger.warning("Auto-start of %s after install failed: %s", mcp_name, exc)
                container_started = False
            await _emit(progress_cb, "start", 90, "Starting container")
    return container_started


# ---------------------------------------------------------------------------
# Catalog install — fetch from GitHub, then call the shared pipeline
# ---------------------------------------------------------------------------

async def install_from_catalog(
    name: str, *, progress_cb: ProgressCb = None, install_version: str | None = None,
    accepted_source: tuple[str, str] | None = None, accepted_manifest_hash: str = "",
) -> dict:
    """Download one MCP folder from ``OtoDock/community-mcps`` and install it.

    Fetches the whole-repo tarball (small — ~50KB at the time of writing),
    extracts just the ``<name>/`` subfolder, hands it to
    :func:`install_from_extracted_folder`. Raises ``HTTPException`` on fetch
    or install failure.

    ``progress_cb`` (optional) is threaded through for live install progress;
    default ``None`` leaves the manager-request/approve caller unchanged.
    ``install_version`` (optional) pins the exact node/python version to install
    (the converge-update path passes the bounded target). ``accepted_source``
    and ``accepted_manifest_hash`` are the admin's switch (see
    :func:`install_from_extracted_folder`).
    """
    if not _is_safe_name(name):
        # Defense-in-depth — endpoint also validates, but the path is built
        # below by string interpolation against the tarball entries, so any
        # callable into this function gets the same check.
        raise HTTPException(400, f"Invalid MCP name: {name!r}")

    from services.community import community_catalog
    await _emit(progress_cb, "fetch", 5, "Downloading from catalog")
    tmp = Path(tempfile.mkdtemp(prefix="mcp-catalog-install-"))
    try:
        # Just the target MCP's folder, checked against its entry in the
        # tarball's own list; the platform floor is that entry's.
        mcp_root, entry = await checked_folder("mcps", name, tmp)
        if mcp_root is None:
            raise HTTPException(
                404,
                f"MCP '{name}' not found in catalog tarball. The catalog may "
                "have been updated since the last list refresh.",
            )
        if entry is not None:
            community_catalog.require_platform_compat(name, entry.get("platform_min_version"))

        return await install_from_extracted_folder(
            mcp_root, progress_cb=progress_cb, install_version=install_version,
            accepted_source=accepted_source,
            accepted_manifest_hash=accepted_manifest_hash,
            from_catalog=True,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Request orchestration — approve / reject / cancel
# ---------------------------------------------------------------------------

_REQUEST_GONE = "This request no longer exists."
_FAILED_REJECT = "This request was approved, but its install failed. Retry the install instead."
_FAILED_CANCEL = "This request was already approved, so it can no longer be cancelled."


def _request_state_sentence(status: str, *, failed: str = "") -> str:
    """Why a request in ``status`` cannot take the action asked: one sentence
    per state, never the state's own word. ``failed`` is the action's
    sentence for a request whose install failed (only an admin retries it)."""
    from storage.mcp import mcp_request_store as rs
    sentences = {
        rs.INSTALLED: "This request was already approved.",
        rs.APPROVED: "This request is being installed right now.",
        rs.INSTALLING: "This request is being installed right now.",
        rs.REJECTED: "This request was already rejected.",
        rs.CANCELLED: "This request was cancelled.",
        rs.INSTALL_FAILED: failed,
    }
    return sentences.get(status) or "This request was already handled."


async def approve_request(
    request_id: int,
    admin_sub: str,
    admin_note: str = "",
    instance_id: int | None = None,
) -> dict:
    """Approve an assignment request: install if needed + enable for agent.

    Returns the updated request row. Status transitions:

    - ``pending → approved → installing → installed`` on success
    - ``pending → approved → installing → install_failed`` on install error
      (the admin can retry later via the same endpoint).

    The MCP is enabled for the requesting agent (``mcp_store.add_agent_mcp``)
    only after the install completes successfully. Notifies the requester
    once the request resolves.

    ``instance_id`` (explicit-mode MCPs only) pins the instance the agent is
    attached to; ``None`` keeps the automatic pick (catch-all / already
    attached / lowest-id). Validated BEFORE any status transition — a 400
    mid-cascade would strand the row in ``installing``, a state the
    transition table only exits via installed/install_failed. Consequently
    ``instance_id`` requires the MCP to already be installed and
    explicit-mode; for a not-yet-installed MCP the admin approves without it
    and the needs-instance retry offers the selector.
    """
    from storage.mcp import mcp_request_store, mcp_store

    req = await asyncio.to_thread(mcp_request_store.get_request, request_id)
    if req is None:
        raise HTTPException(404, _REQUEST_GONE)
    if req["status"] not in mcp_request_store.APPROVABLE:
        raise HTTPException(409, _request_state_sentence(req["status"]))
    # Nobody requests a platform-attached MCP: the request stays pending for the admin to deny.
    if getattr(mcp_registry.get_manifest(req["mcp_name"]), "assignment_mode", "") == _mt.ASSIGNMENT_PLATFORM:
        raise HTTPException(409, _mt.PLATFORM_NOT_REQUESTABLE)

    if instance_id is not None:
        manifest = mcp_registry.get_manifest(req["mcp_name"])
        if manifest is None or getattr(manifest, "assignment_mode", "auto") != "explicit":
            raise HTTPException(
                400, "An instance can be chosen only for an installed MCP that asks for one.",
            )
        _instances = await asyncio.to_thread(
            mcp_store.get_mcp_instances, req["mcp_name"],
        )
        if not any(int(i["id"]) == instance_id for i in _instances):
            raise HTTPException(
                400,
                f"That instance belongs to another MCP. Pick one of {req['mcp_name']}'s instances.",
            )

    # pending → approved → installing in one shot (avoid two notifications).
    if req["status"] == mcp_request_store.PENDING:
        await asyncio.to_thread(
            mcp_request_store.update_status,
            request_id, mcp_request_store.APPROVED, resolved_by=admin_sub, admin_note=admin_note,
        )
    req = await asyncio.to_thread(
        mcp_request_store.update_status, request_id, mcp_request_store.INSTALLING,
    )

    mcp_name = req["mcp_name"]
    agent_slug = req["agent_slug"]
    kind = req.get("kind") or "mcp"

    install_log = ""
    install_failed_msg: str | None = None
    try:
        # Skip the install when the MCP is already on disk and at the current
        # catalog version — the registry's ``get_manifest`` returns ``None``
        # only when the folder is absent. Serialize on the per-MCP install lock
        # so a concurrent direct admin install of the same MCP can't race this
        # on the install dir; re-check inside the lock (the other install may
        # have just landed it while we waited, in which case we no-op).
        from core.credentials import catalog_install_registry
        async with catalog_install_registry.lock_for(mcp_name):
            if mcp_registry.get_manifest(mcp_name) is None:
                if kind == "skill":
                    from services.community import skills_installer
                    install_result = await (
                        skills_installer.install_skill_package_from_catalog(mcp_name)
                    )
                else:
                    install_result = await install_from_catalog(mcp_name)
                install_log = install_result.get("install_log", "")
            else:
                install_log = "Already installed, so nothing was fetched or installed again."
    except HTTPException as exc:
        install_failed_msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    except Exception as exc:
        logger.exception("Unexpected install error for %s", mcp_name)
        install_failed_msg = f"{type(exc).__name__}: {exc}"

    if install_failed_msg:
        updated = await asyncio.to_thread(
            mcp_request_store.update_status,
            request_id, mcp_request_store.INSTALL_FAILED,
            install_log=install_failed_msg,
        )
        # ``install_failed`` is non-terminal (admin may retry) — don't fire
        # the batch-complete roll-up here; only the per-request failure
        # notification, which the batched path also wants to receive so the
        # admin sees the error inline.
        await _notify_request_failed(updated)
        return updated

    # Install OK → converge platform state. The skip branch above never
    # enabled the MCP or started its container ("manifest on disk" is not
    # "enabled and running"), so an approved repo-shipped or previously
    # disabled MCP would otherwise stay invisible at runtime.
    converge_note = await ensure_enabled_and_running(mcp_name)
    if converge_note:
        install_log = (install_log + "\n" if install_log else "") + converge_note

    # Assign the MCP to the agent. ``add_agent_mcp`` is idempotent so a
    # re-request after a previous installed state is safe.
    await asyncio.to_thread(mcp_store.add_agent_mcp, agent_slug, mcp_name)
    from services.remote import tools_ahead
    tools_ahead.after_enable(agent_slug)  # the agent's machines install it now

    # Seed agent_skills rows for the assignment (idempotent), mirroring the
    # manager-enable path — without this an approved MCP's/package's skills
    # have no rows for the Skills tab to toggle until the next manual save.
    _m = mcp_registry.get_manifest(mcp_name)
    for _skill in getattr(_m, "skills", None) or []:
        await asyncio.to_thread(
            mcp_store.ensure_agent_skill,
            agent_slug, _skill.id, True, _skill.default_exclude_from,
        )

    # For explicit-mode MCPs (prometheus, ssh-server, unifi-network, etc.),
    # the manager-enabled flag alone isn't enough — the runtime only
    # delivers env to an agent if at least one ``mcp_instances`` row
    # authorizes them. Make sure that's true before declaring success.
    instance_status, instance_detail = await asyncio.to_thread(
        _ensure_agent_authorized_for_instance_mcp, mcp_name, agent_slug,
        instance_id,
    )
    if instance_status == "no_instances":
        # Roll the agent_mcps assignment back so the manager UI doesn't
        # show a non-functional row. The install itself is fine; only
        # per-agent authorization is missing.
        await asyncio.to_thread(mcp_store.remove_agent_mcp, agent_slug, mcp_name)
        admin_guidance = (
            f"The MCP {mcp_name} needs an instance before an agent can use it. "
            f"Create one in Admin, MCP Servers, {mcp_name}, Instances, with its "
            "credentials. Turn on Available to all agents if you want. Then "
            "approve again."
        )
        updated = await asyncio.to_thread(
            mcp_request_store.update_status,
            request_id, mcp_request_store.INSTALL_FAILED,
            install_log=admin_guidance,
        )
        await _notify_request_failed(updated)
        return updated

    if instance_detail:
        install_log = (install_log + "\n" if install_log else "") + instance_detail

    updated = await asyncio.to_thread(
        mcp_request_store.update_status,
        request_id, mcp_request_store.INSTALLED,
        resolved_by=admin_sub,
        install_log=install_log,
    )
    # Batched rows: suppress the per-request approve notification — the
    # requester gets a single roll-up via _maybe_notify_batch_complete once
    # every row in the batch reaches a terminal state.
    if updated.get("batch_id"):
        await _maybe_notify_batch_complete(updated)
    else:
        await _notify_request_approved(updated)
    return updated


async def reject_request(request_id: int, admin_sub: str, admin_note: str = "") -> dict:
    """Reject a pending request; notifies the requester with the admin's note."""
    from storage.mcp import mcp_request_store
    req = await asyncio.to_thread(mcp_request_store.get_request, request_id)
    if req is None:
        raise HTTPException(404, _REQUEST_GONE)
    if req["status"] != mcp_request_store.PENDING:
        raise HTTPException(409, _request_state_sentence(
            req["status"], failed=_FAILED_REJECT))

    updated = await asyncio.to_thread(
        mcp_request_store.update_status,
        request_id, mcp_request_store.REJECTED,
        resolved_by=admin_sub, admin_note=admin_note,
    )
    if updated.get("batch_id"):
        await _maybe_notify_batch_complete(updated)
    else:
        await _notify_request_rejected(updated)
    return updated


async def cancel_request(request_id: int, user_sub: str) -> dict:
    """Cancel an open pending request. Only the original requester may cancel."""
    from storage.mcp import mcp_request_store
    req = await asyncio.to_thread(mcp_request_store.get_request, request_id)
    if req is None:
        raise HTTPException(404, _REQUEST_GONE)
    if req["requested_by"] != user_sub:
        raise HTTPException(403, "Only the person who asked can cancel this request.")
    if req["status"] != mcp_request_store.PENDING:
        raise HTTPException(409, _request_state_sentence(
            req["status"], failed=_FAILED_CANCEL))

    updated = await asyncio.to_thread(
        mcp_request_store.update_status,
        request_id, mcp_request_store.CANCELLED,
        resolved_by=user_sub,
    )
    if updated.get("batch_id"):
        await _maybe_notify_batch_complete(updated)
    return updated


# The package check lives in its own module and binds this module's rules at
# its end; this import comes last, after every name it reads.
from services.community.package_check import check_package  # noqa: F401
