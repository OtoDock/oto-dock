"""The template's files seeded into a new agent: its context folder, the dashboards and
checks it ships, each person's pinned dashboard, and the per-person setup file."""

from __future__ import annotations

import logging
from pathlib import Path

from core import agent_folder, layout
from services.community.community_agent_template_store import (
    CommunityAgentTemplate,
    substitute_template_vars,
)
from services.infra import safe_fs

logger = logging.getLogger("otodock.community-agent-installer")


def _copy_template_context(
    agent_dir: Path, template: CommunityAgentTemplate, target_slug: str,
) -> tuple[int, bool]:
    """Copy template context/ into agent's config/context/. Returns (count, setup_md_copied).

    ``setup.md`` and every file under ``context/`` are run through
    :func:`substitute_template_vars` so template authors can use
    ``{agent_slug}`` placeholders (for deep-links into the agent's own UI
    or for prompts that reference the slug). The substitution set is
    intentionally narrow — `{agent_slug}` only for v1 — to avoid
    accidentally mangling content that uses braces for other reasons.
    """
    # Written beneath the new agent's real folder with no link followed: a
    # session of the agent may already run while its install finishes.
    from core import agent_folder
    from services.infra import safe_fs
    root, base = agent_folder.beneath_agent(agent_dir / layout.CONFIG, target_slug)
    context = f"{base}/{layout.CONTEXT}"
    safe_fs.mkdirs_beneath(root, context)

    def _write(rel: str, text: str) -> None:
        safe_fs.atomic_write_beneath(root, rel, substitute_template_vars(text, target_slug).encode("utf-8"),
                                     mkdirs=True, fsync=False)
    count = 0
    for rel, content in template.context_files.items():
        # rel is something like "context/methodology.md" — strip the leading "context/"
        rel_stripped = rel.split("/", 1)[1] if rel.startswith("context/") else rel
        _write(f"{context}/{rel_stripped}", content)
        count += 1
    setup_copied = False
    if template.setup_md is not None:
        _write(f"{context}/setup.md", template.setup_md)
        setup_copied = True
    # Per-user onboarding: the canonical copy lives at config ROOT — NOT in
    # context/, so it never auto-loads agent-wide. Substituted once here;
    # per-user seeds are plain copies of this file.
    if template.user_setup_md is not None:
        _write(f"{base}/{_USER_SETUP_FILENAME}", template.user_setup_md)
    return count, setup_copied


# ---------------------------------------------------------------------------
# Dashboard seeding (S5 — template-shipped app dashboards)
# ---------------------------------------------------------------------------

def _seed_dashboards(
    agent_slug: str, template: CommunityAgentTemplate,
    installer_user_sub: str | None,
) -> int:
    """Materialize template dashboards: a source copy under
    ``config/community/dashboards/`` (the late-joiner seed source — the
    persisted template dict carries metadata only), then the pins —
    "agent" visibility = ONE shared row + ``workspace/apps/`` file for the
    whole team; "user" visibility = the INSTALLER's personal pin now (later
    joiners ride ``on_user_added_to_agent``). Pins are HTML-only (actions
    ``[]`` — zero approval surface; the agent can re-pin with actions
    later) and idempotent by the pinned_apps ``(agent, username, slug)``
    upsert key. Returns the number of pins created."""
    if not template.dashboards:
        return 0
    from storage import database as task_store

    count = 0
    for item in template.dashboards:
        html = substitute_template_vars(item.html or "", agent_slug)
        if not html.strip():
            logger.warning("dashboard %s: empty html — skipped", item.slug)
            continue
        _write_seed(agent_slug, f"{layout.CONFIG}/community/dashboards/{item.slug}.html", html)
        if item.visibility == "agent":
            if not _write_seed(agent_slug, f"{layout.WORKSPACE}/apps/{item.slug}.html", html):
                continue
            task_store.upsert_app(
                agent_slug, "", None, item.slug,
                title=item.title,
                rel_path=f"{layout.WORKSPACE}/apps/{item.slug}.html",
                actions_json="[]",
            )
            count += 1
        elif installer_user_sub:
            count += _pin_user_dashboard(
                agent_slug, item.slug, item.title, html, installer_user_sub,
            )
    return count


def _seed_checks(agent_slug: str, template: CommunityAgentTemplate, data: dict) -> dict:
    """Template checks into ``config/checks/`` through the checks' own
    write path (the document, the script, the config commit, the index).
    A check the installer did not consent to lands offered
    (``mandatory: false``); a manager flips it on the Checks page. No
    satellite fan-out here: a fresh agent has no machine yet."""
    from services.checks import documents
    from services.community import template_app_seeder
    out: dict = {"consented": [], "offered": [], "failed": []}
    for item in template.checks:
        entry = template_app_seeder.consent_entry(data, "checks", item.name)
        consented = bool(entry and item.sig and entry.get("sig") == item.sig)
        doc = dict(item.doc)
        if not consented:
            doc["mandatory"] = False
        try:
            documents.write_check(agent_slug, "", doc, item.script,
                                  updated_by=f"template:{template.slug}@{template.version}")
        except documents.CheckError as e:
            out["failed"].append({"name": item.name, "reason": str(e)})
            continue
        (out["consented"] if consented else out["offered"]).append(item.name)
    return out


def _pin_user_dashboard(
    agent_slug: str, slug: str, title: str, html: str, user_sub: str,
) -> int:
    """One per-user dashboard pin: the file under
    ``users/<u>/workspace/apps/`` + a personal pinned_apps row. Returns 1
    on success, 0 when the sub has no username row (nothing to anchor)."""
    from storage import database as task_store

    username = task_store.get_username_by_sub(user_sub)
    if not username:
        return 0
    rel = f"{layout.user_rel(username)}/{layout.WORKSPACE}/apps/{slug}.html"
    # The person's sessions write their workspace: a link at the name is
    # replaced, a link on the way refuses the copy (no row is pinned).
    if not _write_seed(agent_slug, rel, html):
        return 0
    task_store.upsert_app(
        agent_slug, username, user_sub, slug,
        title=title or slug,
        rel_path=rel,
        actions_json="[]",
    )
    return 1


def _write_seed(agent_slug: str, rel: str, text: str, *, exclusive: bool = False) -> bool:
    """A template's copy written beneath the agent's real folder
    (``core/agent_folder.py``) with no link below it followed
    (``safe_fs``). False when a link on the way, or with ``exclusive``
    anything already at the name, refuses it."""
    try:
        safe_fs.atomic_write_beneath(agent_folder.agent_root(agent_slug), rel, text.encode("utf-8"),
                                     mkdirs=True, exclusive=exclusive)
    except FileExistsError:
        return False
    except (OSError, ValueError):
        logger.warning("template copy %s/%s was not written: a link or a file is in its way",
                       agent_slug, rel, exc_info=True)
        return False
    return True


def _read_seed(agent_slug: str, rel: str, *, max_size: int) -> str | None:
    """A template's source copy under ``config/`` (a manager's session
    writes there), read beneath the agent's real folder with no link below
    it followed. None when it is missing, a link, not a plain file or over
    ``max_size``."""
    try:
        return safe_fs.read_bytes_beneath(agent_folder.agent_root(agent_slug), rel,
                                          max_size=max_size).decode("utf-8")
    except (OSError, ValueError):
        return None


def _seed_dashboards_for_user(
    agent_slug: str, template: CommunityAgentTemplate, user_sub: str,
) -> int:
    """Late-joiner seed for "user"-visibility dashboards flagged
    ``auto_pin_for_new_users``. HTML is re-read from the install-time copy
    under ``config/community/dashboards/`` (already slug-substituted).
    Re-fires upsert idempotently; a user's OWN per-user hide of a shared
    template dashboard is never touched (different table)."""
    count = 0
    for item in template.dashboards:
        if item.visibility != "user" or not item.auto_pin_for_new_users:
            continue
        html = _read_seed(agent_slug, f"{layout.CONFIG}/community/dashboards/{item.slug}.html",
                          max_size=_DASHBOARD_SEED_MAX_BYTES)
        if html is None:
            continue
        count += _pin_user_dashboard(agent_slug, item.slug, item.title, html, user_sub)
    return count


# ---------------------------------------------------------------------------
# Per-user setup seeding
# ---------------------------------------------------------------------------

_USER_SETUP_FILENAME = "user-setup.md"


# What a seed reads from the agent's own copies: a dashboard at the template
# store's cap on one, the setup file at a release file's.
_DASHBOARD_SEED_MAX_BYTES = 1024 * 1024


_USER_SETUP_MAX_BYTES = 2 * 1024 * 1024


def seed_user_setup_file(agent_slug: str, user_sub: str) -> int:
    '''Copy ``config/user-setup.md`` into ``users/{u}/context/`` on attach.

    Presence semantics: the canonical file at config root is the onboarding
    source; the per-user copy auto-loads only into that user's sessions, and
    its deletion (``complete_setup(scope="user")``) means completed — so this
    copies only when the user has no copy, and only on genuine attach (the
    admin reseed endpoint opts out: recovery must not resurrect onboarding
    for users who completed it). Deliberately independent of
    ``community_template_data`` — a manually created agent gets the mechanism
    by dropping ``config/user-setup.md``. Returns 1 when a copy was seeded.
    '''
    from storage import database as user_db
    from storage.files import file_tombstones_store

    username = user_db.get_username_by_sub(user_sub) or ""
    if not username:
        return 0
    text = _read_seed(agent_slug, f"{layout.CONFIG}/{_USER_SETUP_FILENAME}",
                      max_size=_USER_SETUP_MAX_BYTES)
    if text is None:
        return 0
    rel = f"{layout.user_rel(username)}/{layout.CONTEXT}/{_USER_SETUP_FILENAME}"
    # Only when the person has no copy: anything at the name (a file, a
    # link) is a copy, and nothing is written through a link.
    if not _write_seed(agent_slug, rel, text, exclusive=True):
        return 0
    # A completed-then-re-attached user has a live delete tombstone for this
    # path — drop it, or the next sync merge would delete the fresh seed.
    file_tombstones_store.drop(agent_slug, rel)
    return 1
