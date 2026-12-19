"""Community-agent install orchestration.

End-to-end flow for installing a community-agents template (or a bundled
template like PA-lite):

1. Parse + validate template via :mod:`services.community.community_agent_template_store`.
2. Pre-flight: every required MCP must exist either in the platform's local
   MCP registry OR in the community MCPs catalog. Hard-error otherwise.
3. Resolve slug collision (return 409 with ``suggested_slug`` for caller).
4. Create the agent row + folder structure (mirror of
   ``api/agents/agents.py::create_agent``, callable without going through HTTP).
5. Auto-assign the installer as manager of the new agent.
6. Cascade MCP enablement:
   - Auto-mode MCP already installed → enable for new agent.
   - Explicit-mode MCP installed with ``assigned_to_all`` instance → enable.
   - Otherwise → admin installer auto-installs inline; manager installer
     creates a batch of ``mcp_assignment_requests`` tagged with one shared
     ``batch_id``.
7. Seed tasks / triggers / notifications from the template manifest
   (idempotent via partial unique indexes).
8. Copy ``context/`` recursively into the new agent's ``config/context/``.
9. Copy ``setup.md`` to ``config/context/setup.md`` if present and notify the
   installer.
10. Fire one combined admin notification per batch (if a batch_id was
    generated).

Every install (PA-lite auto-install at first boot and admin-driven
Browse-Agents installs) goes through :func:`install_from_catalog`, which
fetches the tarball from ``OtoDock/community-agents`` and delegates to
:func:`install_from_extracted_template`. There is no on-disk bundled
template folder anymore — the catalog is the single source of truth.

"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from pathlib import Path

import httpx
from fastapi import HTTPException

import config
from auth import roles
from core import layout
from services.community.community_agent_template_store import (
    CommunityAgentTemplate,
    McpRequirement,
    TemplateValidationError,
    load_template_from_dict,
    template_to_persistable_dict,
)
from services.community.template_file_seeder import (
    _copy_template_context,
    _seed_checks,
    _seed_dashboards,
    _seed_dashboards_for_user,
    seed_user_setup_file,
)
from services.community.template_task_seeder import (  # noqa: F401
    _create_task_idempotent,
    _seed_notifications,
    _seed_notifs_for_user,
    _seed_pins,
    _seed_tasks,
    _seed_tasks_for_user,
    _seed_trigger_with_paired_task,
    _seed_triggers,
    _seed_triggers_for_user,
    resolve_task_pins,
    schedule_notification_row,
    schedule_task_row,
    task_pin_problem,
)

logger = logging.getLogger("otodock.community-agent-installer")


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

async def install_from_catalog(
    template_slug: str,
    target_slug: str,
    installer_user_sub: str | None,
    installer_role: str,
    *,
    display_name: str = "",
    app_consent: dict[str, str] | None = None,
    check_consent: dict[str, str] | None = None,
    consent_by: str = "",
    consent_all: bool = False,
    server_consent: list[str] | None = None,
    counted: bool = False,
) -> dict:
    """Fetch + install a template from ``OtoDock/community-agents``.

    Mirrors :func:`community_installer.install_from_catalog` for MCPs:
    fetches the repo tarball, extracts the ``<slug>/`` subfolder into a
    temp dir, calls :func:`install_from_extracted_template`, then cleans
    up the temp dir.

    ``installer_user_sub`` is the installing user: the admin created by the
    first-boot setup wizard (``api/auth/setup.py``) for the bundled
    ``personal-assistant`` install, or the logged-in user for
    dashboard-driven installs. The ``| None`` is defensive — live callers
    always pass a real sub.

    The consent: the dialog's
    signatures per app and check with the person who gave them, or
    ``consent_all`` for the platform's own default template at first boot —
    the tarball's signatures stand in for a dialog nobody saw, and the
    owner-only rule still applies to every copy.
    """
    from services.community import community_agents_catalog, community_catalog

    # Reject templates that need a newer platform BEFORE fetching the
    # tarball — best-effort: an unreachable registry falls through to the
    # tarball fetch (which fails with its own clearer error when offline).
    try:
        registry = await community_agents_catalog.fetch_registry()
        entry = next(
            (e for e in registry.get("agents", [])
             if e.get("slug") == template_slug),
            None,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError):
        entry = None
    if entry is not None:
        community_catalog.require_platform_compat(
            template_slug, entry.get("platform_min_version"),
        )

    try:
        template, folder = await community_agents_catalog.fetch_template(template_slug)
    except TemplateValidationError as exc:
        raise HTTPException(400, detail={
            "error": "invalid_template", "message": f"Invalid catalog template: {exc}",
            "problems": exc.problems}) from exc
    if consent_all and installer_user_sub:
        app_consent = {a.slug: a.sig for a in template.apps}
        check_consent = {c.name: c.sig for c in template.checks}
        consent_by = installer_user_sub
    elif app_consent and entry is not None:
        from services.community import catalog_apps
        app_consent = catalog_apps.consent_for_shown(entry, template.apps, app_consent)
    try:
        return await install_from_extracted_template(
            template=template,
            target_slug=target_slug,
            installer_user_sub=installer_user_sub,
            installer_role=installer_role,
            source_label=template_slug,
            counted=counted,
            display_name=display_name,
            app_consent=app_consent,
            check_consent=check_consent,
            consent_by=consent_by,
            server_consent=server_consent,
            community_part=True,
        )
    finally:
        # The fetcher's temp dir holds the template and its named entries.
        shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# Core orchestration
# ---------------------------------------------------------------------------

async def install_from_extracted_template(
    *,
    template: CommunityAgentTemplate,
    target_slug: str,
    installer_user_sub: str | None,
    installer_role: str,
    source_label: str,
    template_ref: str | None = None,
    allow_default_for_new_users: bool = True,
    display_name: str = "",
    app_consent: dict[str, str] | None = None,
    check_consent: dict[str, str] | None = None,
    consent_by: str = "",
    server_consent: list[str] | None = None,
    counted: bool = False,
    community_part: bool = False,
) -> dict:
    """Install a parsed template into an agent. ``display_name`` is the
    installer's name for it; empty means the template's. On a hosted install
    the plan's agent cap is asked before anything is made, unless the caller
    counted the agent already (``counted``: a department set's member).

    ``community_part``: the catalog's road says it is the catalog's
    (``install_from_catalog`` alone): the template's persona becomes the
    agent's community's part, read first and written by nothing a session
    reaches, and ``config/agent.md`` starts empty for the agent's own part.
    Every other road (a local folder) keeps ``agent.md`` whole, alone. A
    template whose persona is blank has no community's part.

    ``template_ref`` overrides what lands in the agent's
    ``community_template`` column. Catalog installs leave it unset (the
    template slug), locally authored templates pass ``local:<slug>`` so the
    Browse catalog's installed-as matching can't confuse a local agent with
    the catalog entry that happens to share its slug.

    ``allow_default_for_new_users`` gates the manifest's
    ``default_for_new_users`` block. Attaching every future platform user to
    an agent is an admin decision everywhere else on the platform, so the
    local-template route passes ``False`` for non-admins and reports the
    field as ignored.

    ``app_consent`` / ``check_consent`` are the signatures the installing
    human saw on the dialog, ``consent_by`` that person:
    a matching signature approves the copies that
    person's authority covers; anything else lands on a card, or as an
    offered check. The agent-creator route passes none (a bearer never
    consents). ``server_consent`` names the apps whose server the dialog
    showed (``template_app_seeder.record_consent``).

    Returns an install envelope::

        {
          "agent_slug": "personal-assistant-pro",
          "batch_id": "uuid…" | None,
          "created_requests": [{...}, ...],
          "ready_mcps": ["schedules-mcp", "notifications-mcp", ...],
          "seeded_tasks": 3,
          "task_pins_dropped": ["The task 'digest' runs with no model choice, on its person's own engine or the agent's default engine. …"],
          "seeded_triggers": 0,
          "seeded_notifications": 1,
          "seeded_apps": {"seeded": [...], "user": [...], "pending": [...], "failed": [...]},
          "seeded_checks": {"consented": [...], "offered": [...], "failed": [...]},
          "copied_context": 5,
          "setup_md_copied": True,
        }

    Raises:
        ``HTTPException(400)`` — template validation error or unknown MCP.
        ``HTTPException(409)`` — slug collision; response body carries
            ``suggested_slug`` so the caller can retry.
    """
    from storage.agents import agent_store

    # Pre-flight: every required MCP + skill package must be resolvable.
    await _preflight_check_mcps(template.mcps)
    await _preflight_check_skill_packages(template.skill_packages, installer_role)

    # Slug collision check (don't try to "find a free slug" automatically —
    # the dashboard supplies the user-confirmed target_slug and the unified
    # AgentInstallModal handles auto-suffix retries on 409).
    # Sanitize the caller-supplied slug to a filesystem-safe token BEFORE it is
    # joined to AGENTS_DIR — otherwise '../../x' would create + rmtree OUTSIDE
    # the agents tree (same sanitizer the normal create-agent path uses).
    target_slug = agent_store.sanitize_slug(target_slug)
    if not target_slug:
        raise HTTPException(400, "Invalid agent slug")
    # A reserved slug reads as taken, with agent creation's sentence: the
    # install dialog offers the suggestion on this 409 as for a taken one.
    refusal = agent_store.reserved_slug_refusal(target_slug)
    if refusal is not None or await asyncio.to_thread(agent_store.agent_exists, target_slug):
        suggested = await asyncio.to_thread(_propose_free_slug, target_slug)
        raise HTTPException(
            409,
            detail={
                "error": "slug_taken",
                "suggested_slug": suggested,
                "message": refusal or f"Agent '{target_slug}' already exists",
            },
        )
    if not counted:
        from auth import license
        full = await asyncio.to_thread(license.refuse_new_agents)
        if full:
            raise HTTPException(402, full)
    agent_dir = config.AGENTS_DIR / target_slug
    if agent_dir.exists():
        raise HTTPException(
            409,
            detail={
                "error": "slug_taken",
                "suggested_slug": await asyncio.to_thread(_propose_free_slug, target_slug),
                "message": f"Agent directory '{target_slug}' already exists on disk",
            },
        )

    community_persona = template.prompt_md if community_part and template.prompt_md.strip() else None

    # 1. Create folder structure.
    try:
        await asyncio.to_thread(_create_agent_folder, agent_dir, template, community_persona is not None)
    except Exception as exc:
        logger.exception("Creating the folder of agent %s failed", target_slug)
        if agent_dir.exists():
            shutil.rmtree(agent_dir, ignore_errors=True)
        raise HTTPException(
            500, "Could not create the agent's files. The server log has the details.",
        ) from exc

    # 2. Create DB row.
    #
    # Manifests are engine-agnostic — they don't pin an AI engine or model.
    # Auto-enable the first engine connected on BOTH the platform and the
    # installer's account (claude-code-cli, then codex-cli, never direct-llm),
    # falling back to claude-code-cli, so the installed agent runs zero-config.
    # ``default_model`` stays empty (Auto) and ``default_effort`` empty (High).
    # The allowlist opens like a created agent's: every engine, the primary first.
    from services.engines import engine_resolution, subscription_pool
    execution_path = await asyncio.to_thread(
        subscription_pool.default_execution_layer_for_creator,
        installer_user_sub or "",
    )
    try:
        agent = await asyncio.to_thread(
            agent_store.create_agent,
            target_slug, display_name.strip()[:80] or template.display_name,
            admin_only=False,
            execution_path=execution_path,
            execution_paths=engine_resolution.every_engine(execution_path),
            default_model="",
            default_effort="",
            created_by=installer_user_sub or "",
            color=template.color,
            description=template.description,
            community_template=template_ref or template.slug,
            community_template_version=template.version,
            default_scope=template.default_scope,
            collaborative=template.collaborative,
            team_account=template.team_account,
            team_account_floor=template.team_account_floor,
            community_persona=community_persona,
        )
    except Exception as exc:
        logger.exception("Saving the record of agent %s failed", target_slug)
        shutil.rmtree(agent_dir, ignore_errors=True)
        raise HTTPException(
            500, "Could not save the new agent. The server log has the details.",
        ) from exc

    # A task's own model and engine are judged against the agent just made,
    # once: the record keeps the answer, so every member's copy gets it.
    template, task_pins_dropped = await asyncio.to_thread(resolve_task_pins, target_slug, template)

    # 3. Assign installer as manager, before their consent is recorded: the
    # copies it reaches are read from their standing on the new agent.
    if installer_user_sub:
        try:
            await _assign_installer_as_manager(installer_user_sub, target_slug)
        except Exception:
            logger.exception("Failed to assign installer %s as manager of %s",
                             installer_user_sub, target_slug)

    # Persist the parsed template so on_user_added_to_agent can re-seed
    # per-user items for users attached after the installer, with the
    # baseline an update compares against and the installer's consent.
    from services.community import template_app_seeder
    template_data = template_to_persistable_dict(template, agent_slug=target_slug)
    stamp_core_mcps(template_data, template)
    consent_ignored, app_consents = await asyncio.to_thread(
        template_app_seeder.record_consent, template_data, template, app_consent, check_consent, consent_by,
        agent=target_slug, servers=server_consent)
    await asyncio.to_thread(
        agent_store.set_community_template_data, target_slug, template_data,
    )
    # Copy the manifest's default_for_new_users.role into the agent's own
    # admin-editable column. Empty when the manifest doesn't declare the
    # block (or declares it disabled).
    ignored_fields: list[str] = []
    from services.agents import shared_only_members
    if template.default_for_new_users.get("enabled"):
        if not roles.allowed_on_shared_only(template.default_for_new_users["role"]) \
                and shared_only_members.is_shared_only_row(
                    {"collaborative": template.collaborative,
                     "default_scope": template.default_scope}):
            # A Shared-only agent takes the editor tier: a lower default
            # would attach people who can open no chat there.
            ignored_fields.append("default_for_new_users")
        elif allow_default_for_new_users:
            await asyncio.to_thread(
                agent_store.set_default_for_new_users_role,
                target_slug, template.default_for_new_users["role"],
            )
        else:
            ignored_fields.append("default_for_new_users")

    # 4. Cascade MCPs.
    batch_id: str | None
    batch_id = str(uuid.uuid4())
    cascade = await _cascade_required_mcps(
        mcps=template.mcps,
        source=f"community agent template '{template.slug}' v{template.version}",
        target_slug=target_slug,
        installer_user_sub=installer_user_sub,
        installer_role=installer_role,
        batch_id=batch_id,
    )
    # 4a. The template's tool limits (mcps.json ``limits``): written now,
    # whether or not the tool is enabled yet, so a limit holds from the
    # tool's first session (services/mcp/tool_limits.py).
    if template.tool_limits:
        await asyncio.to_thread(_seed_tool_limits, target_slug, template)
    # 4b. Skill packages: admins install-if-missing directly; managers get a
    # ``kind: "skill"`` request queued for anything not yet installed
    # (request-flow parity with MCPs, 2026-08-27 — preflight no longer
    # hard-fails them). Assign to the agent + seed skill rows for whatever
    # is ready. Per-package failures never abort the agent install.
    skill_results = await _cascade_skill_packages(
        template, target_slug,
        installer_user_sub=installer_user_sub,
        installer_role=installer_role,
        batch_id=batch_id,
    )

    # If no requests landed (MCP or skill), the batch_id is meaningless —
    # null it out for the response envelope.
    if not cascade["created_requests"] and not skill_results.get("requested"):
        batch_id = None

    # 4c. Core MCPs. The manifest only declares what the agent SPECIFICALLY
    # needs; core MCPs (memory, schedules, display…) belong to every agent
    # and the plain create-agent path assigns them too. Additive, so it
    # unions with the cascade above instead of replacing it. This
    # install-time assign (with the create-agent path) IS the core-assignment
    # mechanism — there is no boot backfill — which is also what lets each
    # platform fill in its OWN core set regardless of what the (possibly
    # public) template could name.
    #
    # ``core_mcps: "none"`` (agent.json) opts a single-purpose agent out: it
    # gets ONLY what mcps.json lists, and with no backfill the choice sticks.
    from services.mcp import mcp_registry
    if template.core_mcps == "none":
        logger.info(
            "install %s: core_mcps='none' — skipping core-MCP assignment",
            target_slug,
        )
    else:
        try:
            await asyncio.to_thread(mcp_registry.assign_core_mcps, target_slug)
        except Exception:
            logger.exception("core-MCP assign failed for %s", target_slug)

    # 5. Seed tasks / triggers / notifications / dashboards.
    seeded_tasks = await asyncio.to_thread(
        _seed_tasks, target_slug, template, installer_user_sub,
    )
    seeded_triggers = await asyncio.to_thread(
        _seed_triggers, target_slug, template, installer_user_sub,
    )
    seeded_notifs = await asyncio.to_thread(
        _seed_notifications, target_slug, template, installer_user_sub,
    )
    seeded_dashboards = await asyncio.to_thread(
        _seed_dashboards, target_slug, template, installer_user_sub,
    )
    seeded_apps = await _install_apps(target_slug, template, app_consents, consent_by, installer_user_sub)
    if template.apps:
        logger.info("template %s: apps %s", template.slug, seeded_apps)

    # 6. Copy context/ + setup.md. Apply variable substitution to setup.md
    # so template authors can use {agent_slug} placeholders (handy for
    # links into the agent's own UI like /agents/{agent_slug}/workspace).
    copied_context, setup_copied = await asyncio.to_thread(
        _copy_template_context, agent_dir, template, target_slug,
    )
    if template.user_setup_md is not None and installer_user_sub:
        await asyncio.to_thread(
            seed_user_setup_file, target_slug, installer_user_sub,
        )
    seeded_checks = await asyncio.to_thread(_seed_checks, target_slug, template, template_data)

    # 7. Notifications.
    if batch_id and installer_user_sub:
        from services.community import community_installer
        try:
            await community_installer.notify_batch_created(
                batch_id=batch_id,
                requester_sub=installer_user_sub,
                target_agent_slug=target_slug,
                template_slug=source_label,
            )
        except Exception:
            logger.exception("notify_batch_created failed")

    if setup_copied and installer_user_sub:
        try:
            await _notify_setup_needed(installer_user_sub, target_slug, template.display_name)
        except Exception:
            logger.exception("notify_setup_needed failed")

    return {
        "agent_slug": target_slug,
        "batch_id": batch_id,
        "created_requests": cascade["created_requests"],
        "ready_mcps": cascade["ready_mcps"],
        "seeded_tasks": seeded_tasks,
        "task_pins_dropped": task_pins_dropped,
        "seeded_triggers": seeded_triggers,
        "seeded_notifications": seeded_notifs,
        "seeded_dashboards": seeded_dashboards,
        "seeded_apps": seeded_apps,
        "seeded_checks": seeded_checks,
        "consent_ignored": consent_ignored,
        "copied_context": copied_context,
        "setup_md_copied": setup_copied,
        "skill_packages": skill_results,
        "ignored_fields": ignored_fields,
        "agent": agent,
    }


# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------

async def _preflight_check_mcps(required: list) -> None:
    """Raise 400 if any required MCP isn't resolvable.

    Resolvable means: either the platform has it installed (custom or
    previously installed community), OR the community MCPs catalog has
    it. Otherwise the cascade has nothing to do for that MCP — hard fail
    at install time so the agent isn't half-functional.
    """
    from services.community import community_catalog
    from services.mcp import mcp_registry

    installed = await asyncio.to_thread(mcp_registry.get_all_manifests)
    installed_names = set(installed.keys())

    # Catalog state — failure here shouldn't be fatal (GitHub may be down).
    catalog_names: set[str] = set()
    try:
        registry = await community_catalog.fetch_registry()
        for entry in (registry or {}).get("mcps", []):
            if entry.get("name"):
                catalog_names.add(entry["name"])
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError):
        logger.warning("preflight: community catalog fetch failed — relying on local-installed MCPs only")

    missing = [
        m.name for m in required
        if m.name not in installed_names and m.name not in catalog_names
    ]
    if missing:
        raise HTTPException(
            400,
            detail={
                "error": "missing_mcps",
                "missing": missing,
                "message": (
                    f"Template requires {len(missing)} MCP"
                    f"{'s' if len(missing) != 1 else ''} that are not in the "
                    f"platform OR the community catalog: {', '.join(missing)}"
                ),
            },
        )


async def _preflight_check_skill_packages(
    required: list, installer_role: str,
) -> None:
    '''Raise 400 when a required skill package can't be satisfied.

    One failure mode, checked before any agent state exists: not installed
    AND not in the skills catalog → ``missing_skills`` (nobody could
    satisfy it). Everything else proceeds: admins install-if-missing in the
    cascade; non-admin installers get a ``kind: "skill"`` request queued
    per missing package (request-flow parity with MCPs, 2026-08-27 — the
    old ``skills_require_admin`` hard-fail is gone).
    '''
    if not required:
        return
    from services.community import community_catalog
    from services.mcp import mcp_registry

    installed = await asyncio.to_thread(mcp_registry.get_all_manifests)
    installed_names = set(installed.keys())

    catalog_names: set[str] = set()
    catalog_versions: dict[str, str] = {}
    catalog_labels: dict[str, str] = {}
    try:
        registry = await community_catalog.fetch_skills_registry()
        for entry in (registry or {}).get("skills", []):
            if entry.get("name"):
                catalog_names.add(entry["name"])
                catalog_versions[entry["name"]] = str(entry.get("version") or "")
                catalog_labels[entry["name"]] = str(entry.get("label") or "")
    except (AttributeError, TypeError):
        logger.warning(
            "preflight: skills catalog fetch failed — relying on "
            "local-installed packages only"
        )

    missing = [
        r.name for r in required
        if r.name not in installed_names and r.name not in catalog_names
    ]
    if missing:
        raise HTTPException(
            400,
            detail={
                "error": "missing_skills",
                "missing": missing,
                "message": (
                    f"Template requires skill package"
                    f"{'s' if len(missing) != 1 else ''} not in the platform "
                    f"OR the skills catalog: {', '.join(missing)}"
                ),
            },
        )
    too_old = _skills_older_than_named(required, installed, catalog_versions)
    if too_old:
        raise HTTPException(400, detail={
            "error": "skill_too_old", "names": too_old,
            "message": " ".join(SKILL_TOO_OLD.format(label=catalog_labels.get(n) or n) for n in too_old)
                       + " Try again later.",
        })


#: The install's refusal when nothing can give the version a template names.
SKILL_TOO_OLD = "The skill {label} in the catalog is older than this agent needs."


def _skills_older_than_named(required: list, installed: dict, catalog_versions: dict[str, str]) -> list[str]:
    """The packages a template names at a version that neither the platform
    nor the catalog has. One the catalog does not list (unreachable) is the
    cascade's to report."""
    from services.mcp.manifest_floor import version_key
    out = []
    for r in required:
        want = getattr(r, "version", None)
        if not want or r.name not in catalog_versions:
            continue
        have = installed[r.name].version if r.name in installed else ""
        if version_key(want) <= max(version_key(have), version_key(catalog_versions[r.name])):
            continue
        out.append(r.name)
    return out

#: A manager's update leaves a skill package to an admin.
SKILL_WAITS = "The skill {label} waits for an admin: {reason}."
OTHER_AGENTS = "other agents use it"
SKILLS_OFF = "automatic skill updates are off"
SKILL_NEEDED = "{agent}'s update needs {skill} {version}. An admin updates it on the MCP Servers page."
#: What an admin's update will move, in its dialog.
SKILL_MOVES = "Updates the skill {label} for this agent."
SKILL_MOVES_SHARED = "Updates the skill {label} for this agent and for {others}."


def skill_below_named(req, manifest) -> bool:
    """An installed package below the version the template names."""
    from services.mcp.manifest_floor import version_key
    want = str(getattr(req, "version", None) or "")
    return bool(want) and manifest is not None and version_key(manifest.version) < version_key(want)


async def skill_move_line(req, manifest, agent: str) -> str:
    """The dialog's sentence for a package an admin's update moves, naming
    the other agents that use it (read where the prompt reads it)."""
    from storage.agents import agent_store
    from storage.mcp import mcp_store
    label = manifest.label or req.name
    others = [a for a in await asyncio.to_thread(mcp_store.get_mcp_agents, req.name) if a != agent]
    if not others:
        return SKILL_MOVES.format(label=label)
    names = [(await asyncio.to_thread(agent_store.get_agent, a) or {}).get("display_name") or a for a in others]
    return SKILL_MOVES_SHARED.format(label=label, others=", ".join(names))


async def raise_skill_package(req, agent: str, *, installer_role: str, manifest) -> dict | None:
    """Move an installed package up to the version ``req`` names, once the
    agent has it. An admin's install or update moves it. A manager's moves it
    only when the weekly job would take that version by itself (the Skills
    switch on, nothing but the skills' text, no skill loading in every chat)
    and no other agent uses it; otherwise it waits, and the admins are told
    once. None when the package is at or above the version."""
    from services.community import skills_installer
    from services.mcp import mcp_updater
    from storage.agents import agent_store
    from storage.mcp import mcp_store
    if not skill_below_named(req, manifest):
        return None
    label = manifest.label or req.name
    moved = {"moved": req.name, "label": label, "version": req.version}
    if roles.is_admin(installer_role):
        await skills_installer.install_skill_package_from_catalog(req.name)
        return moved
    others = [a for a in await asyncio.to_thread(mcp_store.get_mcp_agents, req.name) if a != agent]
    waiting_version = ""
    if others:
        reason = OTHER_AGENTS
    elif not await asyncio.to_thread(mcp_updater.skills_auto_update_enabled):
        reason = SKILLS_OFF
    else:
        try:
            await skills_installer.install_skill_package_from_catalog(req.name, unattended=True)
            return moved
        except skills_installer.WaitsForAdmin as waits:
            reason, waiting_version = waits.reason, waits.version
    display = (await asyncio.to_thread(agent_store.get_agent, agent) or {}).get("display_name") or agent
    try:
        # The version that waits is the catalog's, the one the weekly run
        # names too: the admins hear of it once, whichever road meets it.
        waiting_version = waiting_version or await skills_installer.catalog_version(req.name) or str(req.version)
        await skills_installer.tell_admins_waiting_once(
            req.name, waiting_version, SKILL_NEEDED.format(agent=display, skill=label, version=req.version))
    except Exception:
        logger.exception("skill package %s: the admins were not told it waits", req.name)
    return {"waiting": req.name, "label": label, "version": req.version,
            "line": SKILL_WAITS.format(label=label, reason=reason)}


async def _cascade_skill_packages(
    template, target_slug: str, *,
    installer_user_sub: str | None = "",
    installer_role: str = "admin",
    batch_id: str | None = None,
) -> dict:
    '''Satisfy each required skill package for the new agent.

    Installed → assign + seed (any installer). Not installed → an ADMIN
    installer catalog-installs inline; a manager installer files a
    ``kind: "skill"`` request tagged with the install's ``batch_id``
    (request-flow parity with MCPs — approval installs + assigns + seeds
    default-on rows; the template's per-skill config applies only on the
    direct path, a documented divergence).

    Assignment (``add_agent_mcp``) is what makes the package's skills reach
    the session prompt — ``get_skills_for_agent`` only surfaces skills of
    ASSIGNED packages; ``ensure_agent_skill`` alone has zero prompt effect.
    Failures are captured per package (``failed``) and never abort the agent
    install — the agent works, minus that package.
    '''
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store

    ready: list[str] = []
    failed: list[dict] = []
    requested: list[dict] = []
    raised: list[dict] = []
    for req in template.skill_packages:
        try:
            manifest = await asyncio.to_thread(mcp_registry.get_manifest, req.name)
            if manifest is not None:
                step = await raise_skill_package(req, target_slug, installer_role=installer_role, manifest=manifest)
                if step:
                    raised.append(step)
            if manifest is None:
                if not roles.is_admin(installer_role):
                    if not installer_user_sub:
                        failed.append({
                            "name": req.name,
                            "error": "not installed and no requester identity",
                        })
                        continue
                    from storage.mcp import mcp_request_store
                    row = await asyncio.to_thread(
                        mcp_request_store.create_request,
                        req.name, target_slug, installer_user_sub,
                        f"Required by community agent template '{template.slug}'",
                        batch_id,
                        "skill",
                    )
                    requested.append(row)
                    continue
                from services.community import skills_installer
                await skills_installer.install_skill_package_from_catalog(req.name)
            await asyncio.to_thread(mcp_store.add_agent_mcp, target_slug, req.name)
            await _seed_skills_for_mcp(target_slug, req.name, req.skills)
            ready.append(req.name)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            logger.warning(
                "skill package %s failed for %s: %s", req.name, target_slug, detail,
            )
            failed.append({"name": req.name, "error": detail})
        except Exception as exc:
            logger.exception(
                "skill package %s failed for %s", req.name, target_slug,
            )
            failed.append({"name": req.name, "error": f"{type(exc).__name__}: {exc}"})
    return {"ready": ready, "failed": failed, "requested": requested,
            "moved": [r["label"] for r in raised if "moved" in r],
            "waiting": [r["line"] for r in raised if "waiting" in r]}


# ---------------------------------------------------------------------------
# Folder + slug helpers
# ---------------------------------------------------------------------------

def _propose_free_slug(base: str) -> str:
    """Return the first ``base-N`` slug that doesn't collide (a reserved
    slug never: ``base-N`` always carries a dash)."""
    from storage.agents import agent_store
    n = 2
    while True:
        candidate = f"{base}-{n}"
        if not agent_store.agent_exists(candidate):
            return candidate
        n += 1
        if n > 999:  # absurd upper bound
            return f"{base}-{uuid.uuid4().hex[:6]}"


def _create_agent_folder(agent_dir: Path, template: CommunityAgentTemplate, community_part: bool = False) -> None:
    (agent_dir / layout.CONFIG / layout.CONTEXT).mkdir(parents=True, exist_ok=True)
    (agent_dir / layout.WORKSPACE).mkdir(parents=True, exist_ok=True)
    (agent_dir / layout.USERS).mkdir(parents=True, exist_ok=True)
    # Always write the current persona filename regardless of which name the
    # template tarball carried (legacy catalogs still ship prompt.md). With a
    # community's part the agent's own part starts empty.
    persona_file = agent_dir / layout.CONFIG / "agent.md"
    persona_file.write_text("" if community_part else template.prompt_md, encoding="utf-8")


# ---------------------------------------------------------------------------
# Manager assignment
# ---------------------------------------------------------------------------

async def _assign_installer_as_manager(user_sub: str, agent_slug: str) -> None:
    """Add ``user_sub`` as a manager of ``agent_slug``: one additive row under
    the person's row lock, so a concurrent admin change to their other
    agents is never read and written back. An existing row keeps its role.
    """
    from storage import database as task_store

    await asyncio.to_thread(
        task_store.add_user_agent, user_sub, agent_slug, roles.MANAGER, user_sub,
    )
    from services.notifications.notification_manager import invalidate_audience
    invalidate_audience(agent_slug)


# ---------------------------------------------------------------------------
# MCP cascade
# ---------------------------------------------------------------------------

async def _cascade_required_mcps(
    *,
    mcps: list[McpRequirement],
    source: str,
    target_slug: str,
    installer_user_sub: str | None,
    installer_role: str,
    batch_id: str,
) -> dict[str, list]:
    """Enable / request each required MCP for the new agent.

    Per the MCP-cascade matrix:

    - Auto-mode installed → enable for agent (no request).
    - Explicit-mode installed + ``assigned_to_all`` instance → enable + attach
      (no request).
    - Explicit-mode installed + no covering instance → admin installer
      auto-attaches to lowest-id instance (same precedence as runtime env
      delivery) OR fails if zero instances. Manager installer creates an
      ``access`` request tagged with batch_id.
    - Not installed → admin installer auto-installs + enables. Manager
      installer creates an ``install`` request tagged with batch_id.

    Returns ``{"created_requests": [...], "ready_mcps": [...]}``.
    """
    from services.mcp import mcp_registry
    from storage.mcp import mcp_request_store, mcp_store

    created_requests: list[dict] = []
    ready_mcps: list[str] = []

    for req in mcps:
        mcp_name = req.name
        manifest = await asyncio.to_thread(mcp_registry.get_manifest, mcp_name)

        if manifest is None:
            # Not installed — either admin auto-installs or manager queues.
            if roles.is_admin(installer_role):
                # Admin self-installs inline. We model this as creating a
                # request row + immediately approving it — same orchestration
                # as the auto-approve branch in api/mcp/community.py.
                row = await _admin_inline_install(
                    mcp_name=mcp_name,
                    target_slug=target_slug,
                    installer_user_sub=installer_user_sub or "",
                    reason=f"Required by {source}",
                    batch_id=batch_id,
                )
                created_requests.append(row)
                if row["status"] == mcp_request_store.INSTALLED:
                    ready_mcps.append(mcp_name)
            elif installer_user_sub:
                row = await asyncio.to_thread(
                    mcp_request_store.create_request,
                    mcp_name, target_slug, installer_user_sub,
                    f"Required by {source}",
                    batch_id,
                )
                created_requests.append(row)
            continue

        # Installed → check assignment_mode.
        assignment_mode = getattr(manifest, "assignment_mode", "auto")
        if assignment_mode != "explicit":
            # Auto-mode: just enable for the agent (idempotent).
            await asyncio.to_thread(mcp_store.add_agent_mcp, target_slug, mcp_name)
            await _seed_skills_for_mcp(target_slug, mcp_name, req.skills)
            ready_mcps.append(mcp_name)
            continue

        # Explicit-mode: need instance authorization.
        instances = await asyncio.to_thread(mcp_store.get_mcp_instances, mcp_name)
        if any(i.get("assigned_to_all") for i in instances):
            await asyncio.to_thread(mcp_store.add_agent_mcp, target_slug, mcp_name)
            await _seed_skills_for_mcp(target_slug, mcp_name, req.skills)
            ready_mcps.append(mcp_name)
            continue

        if any(target_slug in (i.get("agents") or []) for i in instances):
            await asyncio.to_thread(mcp_store.add_agent_mcp, target_slug, mcp_name)
            await _seed_skills_for_mcp(target_slug, mcp_name, req.skills)
            ready_mcps.append(mcp_name)
            continue

        # No covering instance → admin attaches to lowest-id, or manager queues.
        if roles.is_admin(installer_role) and instances:
            target = sorted(instances, key=lambda i: i["id"])[0]
            await asyncio.to_thread(
                mcp_store.add_agent_to_instance, target["id"], target_slug,
            )
            await asyncio.to_thread(mcp_store.add_agent_mcp, target_slug, mcp_name)
            await _seed_skills_for_mcp(target_slug, mcp_name, req.skills)
            ready_mcps.append(mcp_name)
            continue
        if roles.is_admin(installer_role) and installer_user_sub:
            # Zero instances. Run the same inline-approve the not-installed
            # branch uses so this terminates in the SAME state as its
            # sibling (install step skipped, needs-instance guidance on the
            # request row). Previously this queued a plain ``pending`` row
            # the admin then had to approve at themself, while the
            # not-installed variant of the identical situation surfaced as
            # a guided failure — one situation, two presentations.
            row = await _admin_inline_install(
                mcp_name=mcp_name,
                target_slug=target_slug,
                installer_user_sub=installer_user_sub,
                reason=f"Required by {source}",
                batch_id=batch_id,
            )
            created_requests.append(row)
            if row["status"] == mcp_request_store.INSTALLED:
                ready_mcps.append(mcp_name)
            continue
        if installer_user_sub:
            row = await asyncio.to_thread(
                mcp_request_store.create_request,
                mcp_name, target_slug, installer_user_sub,
                f"Required by {source}",
                batch_id,
            )
            created_requests.append(row)

    if ready_mcps:
        from services.remote import tools_ahead
        tools_ahead.after_enable(target_slug)  # the agent's machines install them now
    return {"created_requests": created_requests, "ready_mcps": ready_mcps}


async def _admin_inline_install(
    *,
    mcp_name: str,
    target_slug: str,
    installer_user_sub: str,
    reason: str,
    batch_id: str,
) -> dict:
    """Create a request row + immediately approve it (admin auto-approve).
    Returns the terminal row.
    """
    from services.community import community_installer
    from storage.mcp import mcp_request_store

    row = await asyncio.to_thread(
        mcp_request_store.create_request,
        mcp_name, target_slug, installer_user_sub, reason, batch_id,
    )
    try:
        terminal = await community_installer.approve_request(
            row["id"], installer_user_sub,
            admin_note="Approved at once, since an admin installed the agent.",
        )
        return terminal
    except Exception:
        logger.exception("Admin inline install failed for %s", mcp_name)
        # Re-fetch the row in whatever state it landed.
        latest = await asyncio.to_thread(mcp_request_store.get_request, row["id"])
        return latest or row


def _seed_tool_limits(agent_slug: str, template: CommunityAgentTemplate) -> None:
    """The template's limits as rows of the picks table: a Read only limit
    records what the labels give today (its first listing fills it when the
    tool is unlisted). A limit on a tool the template does not require
    waits in the table for the tool to be enabled."""
    from services.mcp import outside_picks, tool_listing
    from storage.agents import outside_store
    rows = []
    for lim in template.tool_limits:
        granted = (outside_picks.read_only_functions(tool_listing.server_key_of(lim.mcp))
                   if lim.access == outside_picks.READ_ONLY else [])
        rows.append({"mcp_name": lim.mcp, "access": lim.access, "functions": list(lim.functions),
                     "granted": granted, "governs": lim.governs})
    outside_store.update(agent_slug, upsert_tools=rows)
    logger.info("install %s: %d tool limit(s) written from the template", agent_slug, len(rows))


async def _seed_skills_for_mcp(agent_slug: str, mcp_name: str, skills: list[str]) -> None:
    """Seed per-skill rows for an MCP. Empty ``skills`` list = all default-on."""
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store

    manifest = await asyncio.to_thread(mcp_registry.get_manifest, mcp_name)
    if not manifest:
        return
    chosen = set(skills) if skills else None
    for skill in manifest.skills:
        if chosen is not None and skill.id not in chosen:
            continue
        await asyncio.to_thread(
            mcp_store.ensure_agent_skill, agent_slug, skill.id,
            default_enabled=True,
            default_exclude_from=skill.default_exclude_from,
        )


def stamp_core_mcps(data: dict, template: CommunityAgentTemplate) -> None:
    """The record remembers which core MCPs the platform had when it was
    written (``core_mcps``), so a template update enables only the core
    MCPs the platform gained since — one a manager disabled stays disabled.
    Empty for a template that
    opted out of the core set."""
    from services.mcp import mcp_registry
    data["core_mcps"] = [] if template.core_mcps == "none" else list(mcp_registry.core_mcp_names())


# ---------------------------------------------------------------------------
# User-join hook
# ---------------------------------------------------------------------------

async def _install_apps(agent: str, template: CommunityAgentTemplate, app_consents: dict[str, dict],
                        consent_by: str, installer_sub: str | None) -> dict:
    """The template's apps through the one install of a catalog app, in the
    install envelope's shape. A refused or failed app is reported and never
    aborts the install."""
    from services.community import catalog_apps
    out: dict = {"seeded": [], "user": [], "pending": [], "failed": []}
    for item in template.apps:
        try:
            res = await catalog_apps.install_app(
                agent, item, template=template.slug, entry=item.entry, version=item.version or template.version,
                consent=app_consents.get(item.slug) or {}, by_sub=consent_by or installer_sub or "",
                owner_sub=installer_sub, lone=False)
        except catalog_apps.CatalogAppRefused as exc:
            out["failed"].append({"slug": item.slug, "reason": exc.detail})
            continue
        except Exception as exc:
            logger.exception("template app %s: install failed", item.slug)
            out["failed"].append({"slug": item.slug, "reason": str(exc)})
            continue
        from services.community import template_app_seeder as seeder
        from storage.apps.db_catalog_apps import KIND_USER
        if res["status"] == seeder.SEEDED:
            out["user" if item.visibility == KIND_USER else "seeded"].append(item.slug)
        elif res["status"] in (seeder.PENDING, seeder.FAILED):
            out[res["status"]].append({"slug": item.slug, "reason": res["detail"]})
    return out


def on_user_added_to_agent(
    agent_slug: str, user_sub: str, role: str, *, seed_user_setup: bool = True,
) -> dict[str, int]:
    """Seed per-user template items when a user joins a community-agent template.

    Called from the ASSIGNMENT CALL SITES (the storage fns themselves never
    fire it):
    - ``api/auth/admin_users.py`` — the admin assignment PUT (per added
      agent) and the additive POST (the agents-map "add me" CTA).
    - ``services.community.default_agent_assigner.assign_default_agents`` after the
      auto-attach insert.
    - ``POST /v1/admin/agents/{slug}/reseed-template-items`` for recovery.

    Reads from ``agents.community_template_data`` (persisted at install
    time). No-ops when the agent isn't a community-template install or
    when the template column is empty (e.g. an agent created directly via
    the API/admin rather than from a community template).
    """
    from storage.agents import agent_store

    # user-setup seeding runs BEFORE the community-template guard: it keys on
    # the canonical file's presence, not on template data, so manually
    # created agents participate too.
    user_setup = seed_user_setup_file(agent_slug, user_sub) if seed_user_setup else 0
    # The member's copies of the agent's catalog apps, also before the
    # guard: an agent with no template may hold an app a manager added. A
    # loop-side job (this hook runs in a thread); the count is what was
    # queued.
    from services.community import template_app_seeder
    apps = template_app_seeder.enqueue_for_member(agent_slug, user_sub, role)

    empty = {"tasks": 0, "triggers": 0, "notifications": 0,
             "dashboards": 0, "apps": apps, "user_setup": user_setup}
    agent = agent_store.get_agent(agent_slug)
    if not agent or not agent.get("community_template"):
        return empty
    data = agent_store.get_community_template_data(agent_slug)
    if not data:
        return empty
    try:
        template = load_template_from_dict(data)
    except TemplateValidationError:
        logger.exception(
            "Stored template data for %s failed validation; skipping seed",
            agent_slug,
        )
        return empty
    return {
        "tasks": _seed_tasks_for_user(agent_slug, template, user_sub, role),
        "triggers": _seed_triggers_for_user(agent_slug, template, user_sub, role),
        "notifications": _seed_notifs_for_user(agent_slug, template, user_sub, role),
        "dashboards": _seed_dashboards_for_user(agent_slug, template, user_sub),
        "apps": apps,
        "user_setup": user_setup,
    }


# ---------------------------------------------------------------------------
# Notification helpers
# ---------------------------------------------------------------------------

async def _notify_setup_needed(
    user_sub: str, agent_slug: str, display_name: str,
) -> None:
    from services.notifications import notification_manager
    await notification_manager.fire_notification(
        title=f"Setup required for {display_name}",
        body=(
            f"Your new agent **{agent_slug}** needs to be set up. "
            "Chat with it, and it walks you through its setup. Each "
            "person's own setup, when the template has one, starts by "
            "itself in their own chats."
        ),
        severity="info",
        scope="user",
        target=user_sub,
        source="community_agent",
        source_id=agent_slug,
    )
