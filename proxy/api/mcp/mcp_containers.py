"""A Docker tool's container on the admin's MCP page: the words its row
reads beside Docker's (asleep until its next use, or its last wake failed),
the admin's "Keep running" and its memory limit.
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import config
from auth.providers import UserContext, get_current_user, require_admin
from services.containers import door, idle, lifecycle, state
from services.mcp import (
    compose_rewrite,
    docker_manager,
    mcp_manifest_types as _mt,
    mcp_registry,
)
from storage.mcp import mcp_store

logger = logging.getLogger("otodock.mcp-api")
router = APIRouter()


def status_word(manifest, status: str) -> str:
    """The row's word for an enabled tool: a container the platform drives
    that does not run sleeps until its next use, or did not start when its
    last wake failed; one that wakes now is starting."""
    if not lifecycle.managed(manifest) or status not in (docker_manager.STOPPED, docker_manager.NOT_FOUND):
        return status
    st = state.of(manifest.name)
    if st.waking:
        return docker_manager.STARTING
    return docker_manager.DID_NOT_START if st.failed else docker_manager.SLEEPING


def row_facts(manifest, keep_running: set[str]) -> dict:
    """What the row shows beside the word: whether the tool always runs (one
    of the platform's own that runs with it), the admin's switch (never on a
    hosted install; ``keep_running`` is the stored set, read once for the
    page), and one plain cause of its last failed start."""
    held = state.of(manifest.name).held_since
    left = (idle.hold_bound_s(manifest) - (time.monotonic() - held)) if held else 0
    return {
        "docker_always_on": lifecycle.runs_with_platform(manifest),
        "docker_keep_running": lifecycle.kept_running(manifest.name, keep_running),
        "docker_wake_error": state.plain_cause(manifest.name),
        # It says it is working, so the sweep keeps it awake this much longer.
        "docker_working_minutes": int(left // 60) + 1 if held and left > 0 else 0,
    }


def memory_facts(manifests: dict) -> dict[str, dict]:
    """The memory field of every Docker tool's row: the admin's choice (""
    for the tool's own), the tool's own limit in MB, and whether the hosting
    sets it instead. Reads the database and the tools' files: run it in a
    thread, once for the page."""
    chosen = mcp_store.get_mem_limits()
    hosted = compose_rewrite.memory_managed()
    return {
        name: {"docker_mem_limit": chosen.get(name, ""), "docker_mem_own": compose_rewrite.own_memory_mb(m),
               "docker_mem_forced": hosted}
        for name, m in manifests.items() if lifecycle.managed(m)
    }


#: The route's answer by what ``lifecycle.update_memory`` did.
MEMORY_SAVED = {
    lifecycle.MEMORY_NOW: "Saved. The tool has the new limit now.",
    lifecycle.MEMORY_AT_START: "Saved. The tool takes it when it starts.",
    lifecycle.MEMORY_AT_RESTART: "Saved. It applies when the tool starts again.",
}
MEMORY_REFUSED = "Docker did not change the tool's memory, so nothing was saved. {why}"
MEMORY_HOSTED = "Your hosting plan sets the memory of each tool."


class MemoryLimit(BaseModel):
    limit: str = ""


def _set_memory(manifest, limit: str) -> str:
    """The choice saved and given to the tool at once, under the tool's lock:
    on Docker's refusal the earlier choice and its compose form come back.
    Reads the database and runs Docker: run it in a thread."""
    with state.of(manifest.name).lock:
        before = mcp_store.get_mem_limit(manifest.name)
        mcp_store.set_mem_limit(manifest.name, limit)
        done = lifecycle.update_memory(manifest)
        if done not in lifecycle.MEMORY_DONE:
            mcp_store.set_mem_limit(manifest.name, before)
            try:
                docker_manager.refresh_compose_form(manifest)
            except (OSError, ValueError) as e:
                logger.warning("Docker MCP %s: compose form not written back: %s", manifest.name, e)
        return done


@router.put("/v1/admin/mcps/{name}/docker/memory-limit")
async def memory_limit(name: str, req: MemoryLimit, user: UserContext = Depends(get_current_user)):
    """The admin's memory limit for a Docker tool's own container, one of
    ``compose_rewrite.MEMORY_CHOICES`` or "" for the tool's own. A running
    container takes it at once (``lifecycle.update_memory``); nothing is
    saved when Docker refuses."""
    require_admin(user)
    if compose_rewrite.memory_managed():
        raise HTTPException(403, MEMORY_HOSTED)
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not _mt.is_container(manifest.server):
        raise HTTPException(400, "Not a Docker MCP")
    if not lifecycle.managed(manifest):
        raise HTTPException(409, "This tool runs with the platform, so its memory is set with the platform's.")
    if req.limit and req.limit not in compose_rewrite.MEMORY_CHOICES:
        raise HTTPException(422, f"Choose one of {', '.join(compose_rewrite.MEMORY_CHOICES)}, or the tool's own.")
    done = await asyncio.to_thread(_set_memory, manifest, req.limit)
    if done not in lifecycle.MEMORY_DONE:
        raise HTTPException(502, MEMORY_REFUSED.format(why=done))
    return {"name": name, "memory_limit": req.limit, "message": MEMORY_SAVED[done]}


class KeepRunning(BaseModel):
    keep: bool


@router.put("/v1/admin/mcps/{name}/docker/keep-running")
async def keep_running(name: str, req: KeepRunning, user: UserContext = Depends(get_current_user)):
    """The admin's "Keep running": the tool's container never sleeps, and a
    sleeping one starts now."""
    require_admin(user)
    if config.OTODOCK_CLOUD:
        raise HTTPException(400, "Keep running is unavailable on hosted OtoDock.")
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not _mt.is_container(manifest.server):
        raise HTTPException(400, "Not a Docker MCP")
    if not lifecycle.managed(manifest):
        raise HTTPException(409, "This tool runs with the platform: it is always running.")
    await asyncio.to_thread(mcp_store.set_keep_running, name, req.keep)
    if req.keep and state.of(name).asleep:
        state_row = await asyncio.to_thread(mcp_store.get_mcp_state, name) or {}
        if state_row.get("enabled"):
            door.wake_in_background(manifest)
    return {"name": name, "keep_running": req.keep}
