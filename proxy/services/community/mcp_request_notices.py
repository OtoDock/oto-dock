"""The notifications of the MCP request queue: a new request or batch to every admin, a
batch's completion, and the approved, rejected and failed answers to the requester. Each
names a tool by its label and an agent by its display name, in plain words; a name and a
requester's reason stand as one line of bounded length (``plain_words.one_line``)."""

from __future__ import annotations

import asyncio

from core.plain_words import NAME_LIMIT, TEXT_LIMIT, one_line
from services.mcp import mcp_registry


async def _names(mcp_names: list[str], agent_slug: str) -> tuple[dict[str, str], str]:
    """The tools' labels (``community_agents_catalog.mcp_labels``) and the
    agent's display name (``notification_manager.agent_label``)."""
    from services.community import community_agents_catalog
    from services.notifications import notification_manager
    labels = await community_agents_catalog.mcp_labels(mcp_names)
    return ({n: one_line(label, NAME_LIMIT) for n, label in labels.items()},
            await asyncio.to_thread(notification_manager.agent_label, agent_slug))

# ---------------------------------------------------------------------------
# Notification dispatch
# ---------------------------------------------------------------------------

async def notify_request_created(request: dict) -> None:
    """Notify every admin that a new MCP request landed.

    Batched-request rows (``batch_id`` populated by a community-agent install
    cascade) are skipped — the caller will fire a single combined
    notification via :func:`notify_batch_created`. Lone requests (e.g. via
    ``mcps-mcp`` or the Browse drawer) still fire one notification per admin
    per request, the legacy behavior."""
    if request.get("batch_id"):
        return
    admin_subs = await asyncio.to_thread(_list_admin_subs)
    if not admin_subs:
        return
    from services.notifications import notification_manager
    requester = _format_requester(request)
    labels, agent = await _names([request["mcp_name"]], request["agent_slug"])
    reason = one_line(request.get("reason") or "", TEXT_LIMIT)
    reason_line = f"\n\nReason: {reason}" if reason else ""
    for sub in admin_subs:
        await notification_manager.fire_notification(
            title="MCP request pending",
            body=(
                f"{requester} requested {labels[request['mcp_name']]} for {agent}. "
                f"Review it in Admin, MCP Requests.{reason_line}"
            ),
            severity="info",
            scope="user",
            target=sub,
            source="mcp",
            source_id=str(request["id"]),
        )


async def notify_batch_created(
    batch_id: str,
    requester_sub: str,
    target_agent_slug: str,
    template_slug: str,
    *,
    app_title: str = "",
) -> None:
    """Fire one combined notification per admin for a community-agent
    install batch, or a community app's (``app_title``) added to an agent.
    Skips the requester if they happen to be an admin (admin self-installs
    auto-approve inline anyway — they don't need to be told).
    """
    from storage.mcp import mcp_request_store

    rows = await asyncio.to_thread(mcp_request_store.list_requests_by_batch, batch_id)
    if not rows:
        return
    admin_subs = await asyncio.to_thread(_list_admin_subs)
    admin_subs = [s for s in admin_subs if s != requester_sub]
    if not admin_subs:
        return
    from services.notifications import notification_manager
    requester = _format_requester(rows[0])
    labels, agent = await _names([row["mcp_name"] for row in rows], target_agent_slug)
    summary_lines = []
    for row in rows:
        reason = one_line(row.get("reason") or "", TEXT_LIMIT)
        summary_lines.append(f"- {labels[row['mcp_name']]}" + (f": {reason}" if reason else ""))
    what = (f"wants to add the community app {one_line(app_title, NAME_LIMIT)} to {agent}" if app_title
            else f"wants to install the community agent {agent}")
    body = (
        f"{requester} {what}. {len(rows)} tool{'s need' if len(rows) != 1 else ' needs'} an admin:\n\n"
        + "\n".join(summary_lines)
        + f"\n\nReview {'them' if len(rows) != 1 else 'it'} in Admin, MCP Requests."
    )
    title = (
        f"Community {'app' if app_title else 'agent'} install: {len(rows)} MCP"
        f"{'s need' if len(rows) != 1 else ' needs'} approval"
    )
    for sub in admin_subs:
        await notification_manager.fire_notification(
            title=title,
            body=body,
            severity="info",
            scope="user",
            target=sub,
            source="mcp",
            source_id=f"batch:{batch_id}",
        )


async def _maybe_notify_batch_complete(request: dict) -> None:
    """Called after a request transitions to a terminal state. If the request
    is part of a batch AND every row in the batch is now terminal, fire ONE
    follow-up notification to the requester summarizing the outcome.

    Per-MCP approve/reject notifications are suppressed for batched rows —
    the requester gets a single roll-up instead.
    """
    batch_id = request.get("batch_id")
    if not batch_id:
        return
    from storage.mcp import mcp_request_store

    all_done = await asyncio.to_thread(
        mcp_request_store.all_in_batch_terminal, batch_id,
    )
    if not all_done:
        return
    rows = await asyncio.to_thread(
        mcp_request_store.list_requests_by_batch, batch_id,
    )
    if not rows:
        return
    from services.notifications import notification_manager

    requester = rows[0]["requested_by"]
    labels, agent = await _names([r["mcp_name"] for r in rows], rows[0]["agent_slug"])
    installed = [r for r in rows if r["status"] == mcp_request_store.INSTALLED]
    rejected = [r for r in rows if r["status"] == mcp_request_store.REJECTED]
    cancelled = [r for r in rows if r["status"] == mcp_request_store.CANCELLED]

    lines = [f"Your community agent {agent} is ready."]
    lines.append(f"{len(installed)} of {len(rows)} tool{'s' if len(rows) != 1 else ''} "
                 f"{'was' if len(installed) == 1 else 'were'} approved.")
    if rejected:
        lines.append("\nRejected: " + ", ".join(labels[r["mcp_name"]] for r in rejected))
        for r in rejected:
            if (r.get("admin_note") or "").strip():
                lines.append(f"- {labels[r['mcp_name']]}: {r['admin_note']}")
    if cancelled:
        lines.append("\nCancelled: " + ", ".join(labels[r["mcp_name"]] for r in cancelled))

    severity = "info" if not (rejected or cancelled) else "warning"
    await notification_manager.fire_notification(
        title=f"Community agent {agent}: setup complete",
        body="\n".join(lines),
        severity=severity,
        scope="user",
        target=requester,
        source="mcp",
        source_id=f"batch:{batch_id}",
    )


def _format_requester(request: dict) -> str:
    """Who asked, for notification bodies: the person's name, else their
    email, else ``A manager`` when no joined-user columns are present (e.g.
    deleted user account). A request with no requester is the weekly
    update's (``_ask_admins_once``).
    """
    if request.get("requested_by") == "":
        return "The weekly update"
    name = one_line(request.get("requested_by_name") or "", NAME_LIMIT)
    email = one_line(request.get("requested_by_email") or "", NAME_LIMIT)
    return name or email or "A manager"


async def _notify_request_approved(request: dict) -> None:
    from services.notifications import notification_manager
    if request.get("requested_by") == "":
        return
    labels, agent = await _names([request["mcp_name"]], request["agent_slug"])
    await notification_manager.fire_notification(
        title="MCP request approved",
        body=f"{labels[request['mcp_name']]} is installed and turned on for {agent}.",
        severity="info",
        scope="user",
        target=request["requested_by"],
        source="mcp",
        source_id=str(request["id"]),
    )


async def _notify_request_rejected(request: dict) -> None:
    from services.notifications import notification_manager
    if request.get("requested_by") == "":
        return
    note = request.get("admin_note") or ""
    labels, agent = await _names([request["mcp_name"]], request["agent_slug"])
    body = f"Your request for {labels[request['mcp_name']]} on {agent} was rejected."
    if note:
        body += f"\n\nAdmin note: {note}"
    await notification_manager.fire_notification(
        title="MCP request rejected",
        body=body,
        severity="warning",
        scope="user",
        target=request["requested_by"],
        source="mcp",
        source_id=str(request["id"]),
    )


async def _notify_request_failed(request: dict) -> None:
    from services.notifications import notification_manager
    log_excerpt = (request.get("install_log") or "")[:300]
    # The no-instances outcome is not a failure — the install (if any) went
    # fine and only admin instance work remains — so don't say "failed".
    # Same condition _ensure_agent_authorized_for_instance_mcp reported;
    # detected via the manifest rather than the log text so a reworded
    # guidance string can't silently break the branch.
    manifest = mcp_registry.get_manifest(request["mcp_name"])
    needs_instance = (
        manifest is not None
        and getattr(manifest, "assignment_mode", "auto") == "explicit"
    )
    labels, agent = await _names([request["mcp_name"]], request["agent_slug"])
    tool = labels[request["mcp_name"]]
    if needs_instance:
        title = "MCP needs an instance"
        body = (
            f"{tool} is installed. It needs an instance before {agent} can use it. "
            "Pick or create one in Admin, MCP Requests or MCP Servers. The request then finishes by itself."
        )
    else:
        title = "MCP install failed"
        body = f"{tool} could not be installed for {agent}. An admin can try again in Admin, MCP Requests."
    if log_excerpt:
        body += f"\n\n```\n{log_excerpt}\n```"
    # Notify both the requester and admins so neither side has to chase the
    # failure manually.
    targets = {request["requested_by"]} - {""}
    admin_subs = await asyncio.to_thread(_list_admin_subs)
    targets.update(admin_subs)
    for sub in targets:
        await notification_manager.fire_notification(
            title=title,
            body=body,
            # Platform severity vocabulary is info/success/warning/danger —
            # "error" renders unstyled and plays no sound.
            severity="warning",
            scope="user",
            target=sub,
            source="mcp",
            source_id=str(request["id"]),
        )


def _list_admin_subs() -> list[str]:
    """Return every admin user's ``sub``."""
    from storage.pg import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sub FROM users WHERE role='admin'",
        ).fetchall()
        return [r["sub"] for r in rows]
