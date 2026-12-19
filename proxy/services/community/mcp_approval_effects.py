"""What an approved MCP request makes true: the agent authorized on an instance of an
explicit-mode MCP, and the MCP enabled and running (with the enabled state an install reads
before it replaces a folder)."""

from __future__ import annotations

import asyncio
import logging

import psycopg

from services.mcp import mcp_manifest_types as _mt, mcp_registry

logger = logging.getLogger("otodock.community-installer")


async def _existing_enabled_state(mcp_name: str) -> bool | None:
    """Return the current ``mcp_state.enabled`` for an MCP, or ``None`` if no
    row exists; read off the loop."""
    from storage.mcp import mcp_store
    state = await asyncio.to_thread(mcp_store.get_mcp_state, mcp_name)
    return state.get("enabled") if state else None


# ---------------------------------------------------------------------------
# What an approval makes true
# ---------------------------------------------------------------------------

async def ensure_enabled_and_running(mcp_name: str) -> str:
    """Converge platform state after an approval: enabled + (Docker) running.

    ``approve_request`` marks a request ``installed`` even when the fetch was
    skipped because the manifest folder already existed on disk (repo-shipped
    ``mcps/community/*``, a previously disabled MCP, a rolled-back attempt).
    ``scan_manifests`` seeds community MCPs at ``enabled=False`` and nothing
    on that path enabled the MCP or started its container — the request
    landed ``installed`` while the MCP stayed invisible at runtime. An
    approval (queue approve, admin auto-approve, the instance-save retry
    sweep, the community-agent template cascade) is an explicit "make this
    usable" decision, so converge unconditionally; a platform-wide re-enable
    of a deliberately disabled MCP is surfaced in the returned note, never
    silent.

    Returns an annotation for the request's ``install_log`` ("" when there
    is nothing noteworthy). Never raises — start problems are recorded, not
    fatal, matching the installer's best-effort auto-start. Idempotent after
    a fresh ``install_from_catalog`` (env re-inject is idempotent and a
    running container is left alone).
    """
    from storage.mcp import mcp_store

    notes: list[str] = []
    prior = await _existing_enabled_state(mcp_name)
    if prior is not True:
        from core.credentials import catalog_install_registry
        from services.community import manifest_hosts
        # As the enable route does: an Allow at the same moment is not lost.
        async with catalog_install_registry.lock_for(mcp_name):
            await asyncio.to_thread(mcp_store.set_mcp_enabled, mcp_name, True)
            await asyncio.to_thread(manifest_hosts.after_enable, mcp_name)
        if prior is False:
            notes.append("Turned on again for the whole platform, after it was off.")

    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is not None and _mt.is_container(manifest.server):
        from services.mcp import docker_manager
        try:
            await asyncio.to_thread(docker_manager._inject_mcp_env, manifest)
        except (OSError, ValueError, psycopg.Error) as exc:
            logger.warning(".env refresh failed for %s: %s", mcp_name, exc)
        from services.containers import tool_network
        try:
            from services.mcp import compose_rewrite
            await asyncio.to_thread(compose_rewrite.ensure_pull_compose, manifest)
        except tool_network.NotAnswered as exc:   # the start below asks Docker again
            logger.warning("Compose pre-rewrite skipped for %s: %s", mcp_name, exc)
        except ValueError as exc:
            # Approval context records the problem instead of failing the
            # request; the direct-install route keeps its hard 400.
            notes.append(f"Compose rewrite failed: {exc}")
        except OSError as exc:
            logger.warning("Compose pre-rewrite skipped for %s: %s", mcp_name, exc)
        status = await asyncio.to_thread(
            docker_manager.get_container_status, manifest,
        )
        if status not in docker_manager.STARTED:
            try:
                started = await asyncio.to_thread(
                    docker_manager.start_container, manifest,
                )
                logger.info(
                    "Auto-start %s after approval: ok=%s", mcp_name, started,
                )
                if not started:
                    notes.append(
                        "The container did not start. Check it in Admin, MCP Servers.",
                    )
            except Exception as exc:  # noqa: BLE001  # the approval stands when its container start fails, a note says so
                logger.warning(
                    "Auto-start of %s after approval failed: %s", mcp_name, exc,
                )
                notes.append(f"Container start failed: {exc}")
    return "\n".join(notes)


def _ensure_agent_authorized_for_instance_mcp(
    mcp_name: str, agent_slug: str, instance_id: int | None = None,
) -> tuple[str, str]:
    """Make sure an explicit-mode MCP authorizes ``agent_slug`` via at least one
    instance. No-op for non-explicit (auto-mode) MCPs.

    Returns (status, human_log) where status is one of:

    - ``"not_applicable"`` — MCP is auto-mode; nothing to do.
    - ``"added_to_selected"`` — admin chose an instance on approval; the
      agent was attached to exactly that one. An explicit choice wins over
      the catch-all/already-attached shortcuts — the admin said where the
      agent goes. (The id was validated against this MCP's instances before
      any status transition, so a vanished instance here means it was
      deleted mid-approve — that falls through to the automatic path.)
    - ``"assigned_to_all"`` — a catch-all instance already authorizes everyone.
    - ``"already_authorized"`` — agent was already in some instance's list.
    - ``"added_to_first"`` — agent was attached to the lowest-id instance
      (matches the runtime precedence in
      :func:`mcp_store.get_instance_for_agent_env_delivery`). Admin can move
      the agent to a different instance via the Instances UI if desired.
    - ``"no_instances"`` — explicit-mode MCP with zero instances. Caller
      should treat this as a soft failure and prompt the admin to create
      one before retrying.

    The ``human_log`` is a one-line description suitable for appending to
    the request's ``install_log``.
    """
    from storage.mcp import mcp_store

    manifest = mcp_registry.get_manifest(mcp_name)
    # ``getattr`` with default so test-stub manifests (bare ``object()``)
    # naturally fall through to "not applicable" rather than raising.
    if not manifest or getattr(manifest, "assignment_mode", "auto") != "explicit":
        return ("not_applicable", "")

    instances = mcp_store.get_mcp_instances(mcp_name)
    if not instances:
        return ("no_instances", "")

    if instance_id is not None:
        chosen = next(
            (i for i in instances if int(i["id"]) == instance_id), None,
        )
        if chosen is not None:
            mcp_store.add_agent_to_instance(chosen["id"], agent_slug)
            return (
                "added_to_selected",
                f"Attached the agent to the instance '{chosen['instance_name']}', "
                "which the admin chose when approving.",
            )
        # Deleted between validation and here — automatic path below.

    if any(i["assigned_to_all"] for i in instances):
        return ("assigned_to_all", f"Authorized via catch-all instance.")

    if any(agent_slug in i["agents"] for i in instances):
        return ("already_authorized", f"Agent already attached to an instance.")

    target = sorted(instances, key=lambda i: i["id"])[0]
    mcp_store.add_agent_to_instance(target["id"], agent_slug)
    return (
        "added_to_first",
        f"Attached the agent to the instance '{target['instance_name']}', "
        "the oldest one. An admin can change it in the MCP's Instances.",
    )
