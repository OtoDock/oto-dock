"""The admins hear once which skills the bound on an always-loaded skill
changed (``mcp_manifest_parse._bounded_loading``): a tool that does not ship
with the platform loads a skill past ``ALWAYS_MAX_BYTES`` when needed, and
an install made before the bound sees its first start say so."""

from __future__ import annotations

#: The (tool, skill) names the admins were told of, so a later start tells
#: only a new one.
TOLD = "skills_bound_told"
NOTICE_TITLE = "A long skill now loads when needed"
LINE = "{tool}'s skill {skill} now loads when needed: it is longer than a skill that loads in every chat may be."


async def tell_admins() -> str | None:
    """At a start (``startup_jobs._boot_continue``): one notice naming each skill
    the bound changed that the admins were not told of. None when there is
    none."""
    from services.mcp import mcp_manifest_parse, mcp_registry
    from services.notifications import notification_manager
    manifests = mcp_registry.get_all_manifests()
    items = [(f"{tool}/{skill}", f"{tool}/{skill}",
              LINE.format(tool=(getattr(manifests.get(tool), "label", "") or tool), skill=skill))
             for tool, skill in sorted(mcp_manifest_parse.BOUNDED)]
    told = await notification_manager.tell_admins_once(
        TOLD, items, title=NOTICE_TITLE, source="mcp", source_id="skills/bound",
        current={slot for slot, _key, _line in items})
    return f"the admins told of {told} long skill(s) that now load when needed" if told else None
