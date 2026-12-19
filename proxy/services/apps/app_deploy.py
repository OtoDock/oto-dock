"""Deploying a folder app.

``deploy_folder`` is the one path from a working tree to a release the
viewers are served: pull the folder through from a satellite when the
session runs there, validate ``app.json`` (the whole manifest and the
caps), copy the tree into the next release slot, then either park it as a
pending release (the per-app switch, or a manifest that is not approved)
or take it live: copy the database BEFORE the new server starts (a server
migrates at start), start the new release next to the old one, switch
when it answers ``/_health``, point the row, prune. A failed start
removes the copy and leaves the old release serving. Rollback restores
the copy taken before the current release went live, after snapshotting
the database as it is now. Synchronous helpers run off the loop; the
async entry points take the row's deploy lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

import config
from auth import roles
from core import agent_folder
from services.apps import (
    app_db,
    app_folders,
    app_sandbox,
    app_supervisor,
    outside_reach,
    releases,
)
from services.apps.app_json import (
    APP_JSON_MAX_BYTES as APP_JSON_MAX_BYTES,
    EXPORT_NAME_RE as EXPORT_NAME_RE,
    MAX_FILE_PREFIXES as MAX_FILE_PREFIXES,
    NEVER_SEGMENTS as NEVER_SEGMENTS,
    SECRET_NAME_RE as SECRET_NAME_RE,
    DeployError,
    Manifest,
    confine_to_scope,
    live_declaration,
    read_app_json,
    require_entry_page,
    validate_app_json,
    validate_exports as validate_exports,
    validate_external as validate_external,
    validate_handlers as validate_handlers,
    working_manifest,
)
from services.apps.app_quota import quota_preflight
from services.apps.audience import _notify_pending, notice_floor
from services.apps.releases import _deploy_lock
from services.infra import path_confinement, safe_fs
from storage import database as task_store
from storage.pg import run_db

logger = logging.getLogger("otodock.apps")

# The deploy answer's ``status``: what ``deploy_folder`` and the approve /
# reject routes return, what the hooks forward to the display MCP verbatim.
# ``ok`` — a release went live; ``refused`` — the static or rendered checks
# said no (the pins hook's lint says the same word); ``pending approval`` —
# the release is parked on the card; ``rejected`` — the human Reject route
# removed the parked copy (never a ``deploy_folder`` outcome). The persisted
# ``pinned_apps.deploy_state`` is ``db_apps.DEPLOY_*`` (idle | pending), a
# different machine.
RESULT_OK = "ok"
RESULT_REFUSED = "refused"
RESULT_PENDING_APPROVAL = "pending approval"
RESULT_REJECTED = "rejected"
# Why a release that turns the per-app switch off parks:
# a deploy raises the switch, only a person lowers it.
LOWERS_APPROVAL = "turns off approval for every deploy"
ROLLBACK_ADDS_SERVER = ("The release before this one has a server and the live one has none. "
                        "A person rolls it back from the app's menu.")
# The agent never rolls an app's keys back to another program: a person does.
ROLLBACK_KEYS = ("Rolling back '{slug}' waits for a person, because it brings the app's keys to another "
                 "program. Tell the user to open the app at /apps/{app_id} and roll it back from its menu.")
# An agent's folder the install's operator made a link (core/agent_folder.py):
# a new release opens beneath the agents folder (releases.agents_rel), so it
# is refused there.
LINKED_AGENT_FOLDER = f"{agent_folder.LINKED_FOLDER} The release that is live keeps serving."
RESULTS: frozenset[str] = frozenset({RESULT_OK, RESULT_REFUSED, RESULT_PENDING_APPROVAL, RESULT_REJECTED})
# Why a copy an import made waits: its release is not the tree the import
# wrote (``ImportedTree``).
FOLDER_CHANGED = "The app's files changed while this copy was made."


@dataclass(frozen=True)
class ImportedTree:
    """What an import wrote into a working folder: the manifest it wrote,
    validated with the import's own files, and the hash a release cut of
    exactly those bytes carries (``releases.cut_folder_release``)."""
    manifest: Manifest
    tree_sha: str

PULL_MAX_FILES = 200
PULL_MAX_BYTES = 32 * 1024 * 1024
KEEP_ROLLBACK_SNAPSHOTS = 3


async def pull_folder(session_id: str, rel_dir: str) -> int:
    """Bring a satellite session's working folder to the platform tree,
    file by file, within the caps; files the satellite no longer has are
    removed platform-side. Returns the number of files pulled.

    A listing with no app file (the folder is missing on the machine, never
    synced down, or holds only what a pull skips) refuses: the manifest
    cannot tell a missing folder from an emptied one, and dropping the
    platform copy on either would lose the app."""
    from core.remote import remote_file_flow
    listing = await remote_file_flow.list_remote_entries(session_id, rel_dir, report_skipped=True)
    if listing is None:
        raise DeployError("could not list the folder on your machine. Check that the machine is connected")
    wanted = []
    # What the machine could not read is neither pulled nor taken for gone:
    # the platform's copy of such a file, and of everything under such a
    # folder, stays as it is.
    unread: set[str] = set()
    unread_dirs: list[str] = []
    for entry in listing:
        rel = entry["path"]
        if entry.get("skipped"):
            if entry.get("dir"):
                if not rel or rel_dir.startswith(rel.rstrip("/") + "/") or rel == rel_dir:
                    raise DeployError(f"your machine cannot read the folder {rel_dir}, so "
                                      "nothing was changed")
                unread_dirs.append(rel[len(rel_dir):].lstrip("/").rstrip("/") + "/")
            else:
                unread.add(rel[len(rel_dir):].lstrip("/"))
            continue
        inner = rel[len(rel_dir):].lstrip("/")
        parts = inner.split("/")
        if any(p.startswith(".") for p in parts) or "node_modules" in parts or parts[0] == "data":
            continue
        wanted.append((rel, inner))
    if not wanted:
        raise DeployError(f"the folder {rel_dir} is missing or empty on your machine, so "
                          "nothing was changed")
    if len(wanted) > PULL_MAX_FILES:
        raise DeployError(f"the folder has more than {PULL_MAX_FILES} files. Trim it. Its "
                          "node_modules and data folders do not count")
    info = remote_file_flow._get_remote_session_info(session_id)
    agent_dir = config.get_agent_dir(info.agent_name) if info else None
    # The pulls below replace the platform's files and the step after them
    # removes the ones the machine lacks: all or nothing, by the turn-end
    # write-back's own rule.
    for rel, _inner in wanted:
        if not await remote_file_flow.write_back_allowed(
                session_id, info.agent_name if info else "", rel):
            raise DeployError(f"this session may not copy files from your machine into "
                              f"{rel_dir}, so nothing was changed")
    total = pulled = 0
    clash: list[tuple[str, bool]] = []      # a copy here that is not what the person sees there
    for rel, _inner in wanted:
        path = await remote_file_flow.pull_through(session_id, rel, clash=clash)
        if clash or path is None:
            raise DeployError(f"{remote_file_flow.clash_reason(rel, clash[0][1])} Nothing was changed." if clash
                              else f"could not read {rel} from your machine")
        pulled += 1
        with contextlib.suppress(OSError):
            total += path.lstat().st_size
        if total > PULL_MAX_BYTES:
            raise DeployError(f"the folder is larger than {PULL_MAX_BYTES // (1024 * 1024)} MB")
    if agent_dir is not None:
        try:
            root = path_confinement.join_under(agent_dir, rel_dir)
        except path_confinement.PathOutsideRoot as exc:
            raise DeployError("the folder is outside your workspace") from exc
        keep = {inner for _rel, inner in wanted} | unread

        def _absent() -> list[str]:
            present = releases.walk_tree(root) if root.is_dir() else []
            return [rel_path for rel_path, _p in present
                    if rel_path not in keep and not any(rel_path.startswith(d) for d in unread_dirs)]

        def _drop(rel_paths: list[str]) -> None:
            for rel_path in rel_paths:
                try:
                    agents_root, rel = releases.agents_rel(root / rel_path)
                    safe_fs.unlink_beneath(agents_root, rel, missing_ok=True)
                except OSError as e:
                    logger.warning("App deploy: %s was not removed (%s)", rel_path, e.strerror or e)

        try:
            absent = await asyncio.to_thread(_absent)
        except releases.ReleaseInvalid as e:
            raise DeployError(str(e)) from e
        # A removal is a write-back of the machine's absence: the same gate.
        removable = [p for p in absent if await remote_file_flow.write_back_allowed(
            session_id, info.agent_name if info else "", f"{rel_dir}/{p}")]
        await asyncio.to_thread(_drop, removable)
    return pulled


def changed_files(old_dir: Path | None, new_dir: Path) -> dict:
    """What a release changes against another: from the two manifests."""
    new = (releases.read_manifest(new_dir) or {}).get("files", {})
    old = (releases.read_manifest(old_dir) or {}).get("files", {}) if old_dir else {}
    added = sorted(p for p in new if p not in old)
    removed = sorted(p for p in old if p not in new)
    changed = sorted(p for p in new if p in old and new[p].get("sha256") != old[p].get("sha256"))
    return {"added": added, "removed": removed, "changed": changed}


def _prune_rollback_snapshots(row: dict) -> None:
    base = releases.app_release_dir(row)
    snaps = sorted(n for n in releases.entries(base)[1] if n.startswith("rollback-") and n.endswith(".sqlite"))
    for old in snaps[:-KEEP_ROLLBACK_SNAPSHOTS] if len(snaps) > KEEP_ROLLBACK_SNAPSHOTS else []:
        with contextlib.suppress(OSError):
            safe_fs.unlink_beneath(*agent_folder.beneath_agent(base / old, row["agent"]), missing_ok=True)


# ── the pipeline ────────────────────────────────────────────────────────────


async def go_live(row: dict, n: int, *, start: bool = True) -> dict:
    """Take release ``n`` live (the caller holds the row's deploy lock):
    snapshot the database, start the new server next to the old one, switch
    on health, point the row, prune, announce. A failed start removes the
    copy and raises ``DeployError``; the old release keeps serving. A
    template seed passes ``start=False``:
    the row is pointed and the server starts on the first
    open (``app_supervisor.ensure_up``), never at the seed."""
    new_dir = releases.app_release_dir(row) / str(n)
    # A single-file app's release is its page (``release_hold.park_page``).
    page = releases.MANIFEST_NAME if task_store.app_kind_of(row).serves_tree else "index.html"
    if not releases.is_plain_file(new_dir, page):
        raise DeployError(f"release {n} is not on disk")
    # The copy's own app.json is the manifest on the row, or it never goes live.
    if page == releases.MANIFEST_NAME and not await asyncio.to_thread(outside_reach.copy_is_row, row, new_dir):
        await asyncio.to_thread(releases.remove_tree, new_dir)
        await run_db(task_store.set_deploy_state, row["id"], deploy_state=task_store.DEPLOY_IDLE, pending_release=0)
        await _restore_live_manifest(row)
        raise DeployError(outside_reach.COPY_CHANGED)
    # Secrets: a release never goes live while a required secret
    # has no value (the approve route refuses with the same words).
    from services.apps import app_secrets
    waiting = await asyncio.to_thread(app_secrets.waiting_reason, row)
    if waiting:
        raise DeployError(app_secrets.waiting_refusal(row, waiting))
    # The folders the manifest declares, before the server that lists them
    # starts.
    folders = (await asyncio.to_thread(app_folders.ensure_created_dirs, row)
               if app_folders.declares_folders(row) else None)
    await asyncio.to_thread(app_db.snapshot_db, row, releases.db_before_path(row, n))
    started = False
    if start and app_sandbox.server_entry(new_dir) and task_store.app_actions_approved(row):
        try:
            await app_supervisor.start(row, app_supervisor.LIVE, release_dir=new_dir)
            started = True
        except (app_sandbox.AppStartError, app_supervisor.AppUnavailable) as e:
            await asyncio.to_thread(releases.remove_tree, new_dir)
            await run_db(task_store.set_deploy_state, row["id"], deploy_state=task_store.DEPLOY_IDLE,
                         pending_release=0)
            raise DeployError(f"the new release did not start, the previous one keeps "
                              f"serving: {e}") from e
    try:
        rel, sha = await asyncio.to_thread(releases.point_to, row, n)
        fresh = await run_db(task_store.set_app_release, row["id"], rel, sha) or row
    except BaseException:
        # The row still names the old release, and the caller removes this
        # copy: the server started from it stops with it.
        if started:
            await asyncio.shield(app_supervisor.stop(row["id"], app_supervisor.LIVE))
        raise
    fresh = await run_db(task_store.set_deploy_state, fresh["id"], deploy_state=task_store.DEPLOY_IDLE,
                         pending_release=0) or fresh
    if not started:
        # The server that serves is the old release's (or none): it stops, so
        # the next open starts what this release serves.
        await app_supervisor.stop(row["id"], app_supervisor.LIVE)
    await asyncio.to_thread(releases.mark_served, fresh, n, releases.current_number(row))
    await asyncio.to_thread(outside_reach.went_live, fresh)
    await asyncio.to_thread(releases.prune, fresh)
    # The handler schedules follow the manifest that just went live.
    from services.apps import app_handlers
    try:
        await app_handlers.sync_rows(fresh)
    except Exception:
        logger.exception("App %s: handler rows out of step after go-live", row.get("slug"))
    from services.apps.audience import announce_deploy
    screens = await announce_deploy(fresh, n, file_updated=False)
    logger.info("App deployed: app=%s release=%d screens=%d", row.get("slug"), n, screens)
    return {"status": RESULT_OK, "app_id": row["id"], "release": n, "screens": screens,
            **({"folders": folders} if folders is not None else {})}


async def deploy_folder(agent: str, username: str, owner_sub: str | None, slug: str,
                        source_dir: Path, rel_dir: str, *, session_id: str = "",
                        cold: bool = False, approve_as: str = "",
                        template_ref: str | None = None,
                        origin: tuple[str, str] | None = None,
                        hold: bool = False, consent_tree: str = "", consent_server: bool = False,
                        consent_recorded: bool = False, written: ImportedTree | None = None) -> dict:
    """The whole pipeline for one working folder; raises ``DeployError``
    with the reason for the agent. ``hold`` parks the release for a person
    whatever the manifest says (a release another agent's app sent,
    services/apps/app_follow.py).

    ``written`` is what an import wrote into the folder
    (``app_blueprints.import_folder``): the row and any approval take its
    manifest, never the folder's, and a release whose tree hash is not the
    import's waits for a person (``folder_changed`` in the answer, the
    reason in ``consent_refused`` under a consent). A deploy from a
    session hands nothing over and reads the folder.

    A template seed runs it ``cold``:
    no rendered check (the catalog's gate looked at the app) and no server
    start (the first open starts it); with ``approve_as`` the manifest is
    approved on behalf of that person, whose consent the seeder already
    judged (the target checks a human approval makes run here too, on the
    targets alone once that person is gone or when the consent holds the
    reach it was given with, ``consent_recorded``, and a failing one leaves the
    release pending with the reason in ``consent_refused``); the approval
    records no role (``approved_role`` ''); ``template_ref`` stamps the row, ``origin`` (a
    template's slug and version) where the app's code came from
    (app_blueprints.py). ``consent_tree`` is the tree the consent names
    (``template_app_seeder.consent_reach``): it covers a server only on a
    cut of that tree (``releases.code_sha``), and on a row with a release
    live only with ``consent_server`` (its dialog showed the server)."""
    confine_to_scope(agent, username, source_dir)
    if session_id:
        from core.remote import remote_file_flow
        if remote_file_flow.is_remote_session(session_id):
            pulled = await pull_folder(session_id, rel_dir)
            logger.info("App deploy: pulled %d file(s) of %s from the satellite", pulled, rel_dir)
    if not await asyncio.to_thread(source_dir.is_dir):
        raise DeployError(f"no folder at apps/{slug} in your scope")
    # The tree first (no link anywhere in it), then its manifest and page,
    # each read without following a link.
    try:
        release_bytes = await asyncio.to_thread(releases.tree_bytes, source_dir)
    except releases.ReleaseInvalid as e:
        raise DeployError(str(e)) from e
    if written is None:
        doc = await asyncio.to_thread(read_app_json, source_dir)
    await asyncio.to_thread(require_entry_page, source_dir)
    existing = await run_db(task_store.get_app_by_slug, agent, username, slug)
    # A deploy while a release waits for approval REPLACES the waiting copy:
    # nothing of it went live, the card re-renders on the new state, and the
    # agent that saw a problem in the pictures ships the fix at once instead
    # of asking the user to approve a release it already wants to replace.
    # The replacement takes a new number, so a card still showing the old
    # copy cannot approve it.
    superseded = 0
    was_manager = was_lowering = was_keyed = False
    was_floor = roles.EDITOR
    if existing is not None:
        if not task_store.app_kind_of(existing).serves_tree and (existing.get("release_path") or
                                                          existing.get("rel_path", "").endswith(".html")):
            raise DeployError(f"'{slug}' is pinned as a single-file app. Unpin it first, "
                              "or use another slug for the folder")
        superseded = int(existing.get("pending_release") or 0)
        # Whether the copy this deploy replaces waited for a manager already,
        # and whether it turned approval off: read while it is on disk.
        was_manager = bool(superseded) and await run_db(outside_reach.needs_manager, existing)
        was_lowering = bool(superseded) and await asyncio.to_thread(release_lowers_approval, existing,
                                                                    superseded)
        was_keyed = bool(superseded) and await asyncio.to_thread(releases.pending_brings_secrets, existing)
        if superseded:
            # Who heard of the copy this deploy replaces (its row still
            # carries that copy's manifest).
            from services.apps import app_secrets
            was_waiting = await asyncio.to_thread(app_secrets.waiting_reason, existing)
            was_floor = await asyncio.to_thread(notice_floor, existing, was_waiting, manager=was_manager,
                                                lowers=was_lowering, keys=was_keyed)
    elif await run_db(task_store.count_apps, agent, username) >= task_store.MAX_APPS_PER_SCOPE:
        # The same cap a single-file pin meets (``pins.py``): a folder row
        # is a tab on the same strip.
        raise DeployError(f"the limit of {task_store.MAX_APPS_PER_SCOPE} apps is reached. Unpin one first")
    if written is not None:
        m = written.manifest
    else:
        m = await asyncio.to_thread(validate_app_json, doc, agent, not username, source_dir)
    # The static checks: a problem the sandbox
    # would hit refuses the deploy before any row is touched, with the file
    # and the line for the agent; warnings ride in the answer.
    from services.apps import app_lint
    try:
        files = await asyncio.to_thread(releases.walk_tree, source_dir)
    except releases.ReleaseInvalid as e:
        raise DeployError(str(e)) from e
    findings = await asyncio.to_thread(app_lint.lint_tree, source_dir, files,
                                       app_lint.declared_from_manifest(m))
    lint = app_lint.summary(findings)
    if lint["problems"]:
        return {"status": RESULT_REFUSED, "slug": slug, **lint}
    # An app open to outside people carries its list in every release:
    # refused before the row is touched.
    refused = await run_db(outside_reach.release_refusal, existing, json.loads(m.external_json or "{}"),
                           json.loads(m.files_json or "{}"))
    if refused:
        raise DeployError(refused)
    row = await run_db(
        task_store.upsert_app, agent, username, owner_sub, slug,
        title=m.title or (slug if existing is None else None),
        rel_path=rel_dir, actions_json=m.actions_json, kind=task_store.APP_KIND_FOLDER,
        blocks=m.blocks(), template_ref=template_ref,
        from_template=origin[0] if origin else None, from_version=origin[1] if origin else None,
    )
    # The contract: a deploy raises the per-app switch at once and
    # never lowers it: a release whose app.json says false parks, and a manager
    # who approves that release lowers it (``approve_pending``). A new app
    # starts with it on while the admin's company default says so.
    from services.apps import release_hold
    if (m.requires_approval or (existing is None and await run_db(release_hold.every_release_waits))) \
            and not row.get("deploy_requires_approval"):
        row = await run_db(task_store.set_deploy_state, row["id"], requires_approval=True) or row
    consent_refused = ""
    if approve_as and not task_store.app_actions_approved(row):
        from auth.providers import user_context_for_sub
        from services.apps.manifest import _manifest_target_error
        # A consent that holds its reach covers its copies whoever its person
        # is now: the targets alone, as a press judges them. Any other is
        # judged on its person as their click would be, while they stand.
        approver = None if consent_recorded else await asyncio.to_thread(user_context_for_sub, approve_as)
        consent_refused = await asyncio.to_thread(_manifest_target_error, row, approver)
        # The consent approves like a person's click, but never stands for
        # a manager (the manager rule): it records no role, so a team app's
        # script gets no grant from it. A change in what the app opens to
        # external identities tells the managers.
        from services.mcp import outside_picks
        if not consent_refused:
            consent_refused = await run_db(outside_picks.approval_refusal, row, "")
        if not consent_refused:
            await run_db(task_store.approve_app_actions, row["id"],
                         task_store.manifest_sig(row), approve_as, approved_role="")
            row = await run_db(task_store.get_app, row["id"]) or row
            await asyncio.to_thread(outside_reach.approved_again, row)
            await run_db(outside_picks.app_released, row)
    async with _deploy_lock(row["id"]):
        # The row as it stands now: an approval that held the lock while
        # this deploy waited took the waiting copy live, and a live release
        # is not this deploy's to replace.
        row = await run_db(task_store.get_app, row["id"]) or row
        # Raised again under the lock: an approval that lowered the switch
        # while this deploy waited must not let this release go live unasked.
        if m.requires_approval and not row.get("deploy_requires_approval"):
            row = await run_db(task_store.set_deploy_state, row["id"], requires_approval=True) or row
        if superseded and int(row.get("pending_release") or 0) == superseded:
            await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(superseded))
            row = await run_db(task_store.set_deploy_state, row["id"], deploy_state=task_store.DEPLOY_IDLE,
                               pending_release=0) or row
        else:
            superseded = 0
        why = await asyncio.to_thread(quota_preflight, row, source_dir, release_bytes)
        if why:
            await _restore_live_manifest(row)
            raise DeployError(why)
        # A release that brings a server where the live one has none waits
        # for a person (``releases.adds_server``). Read before the cut, which
        # takes the number of a live copy that is gone.
        live_serves = await asyncio.to_thread(releases.live_runs_server, row)
        # A row from before the record of what served gets it now, before this
        # cut, so the copy it cuts is never taken in.
        await asyncio.to_thread(releases.seed_served, row)
        try:
            rel, sha, n = await asyncio.to_thread(releases.cut_folder_release, row, source_dir,
                                                  after=superseded)
        except releases.ReleaseInvalid as e:
            await _restore_live_manifest(row)
            raise DeployError(str(e)) from e
        except safe_fs.SafeFsError as e:
            await _restore_live_manifest(row)
            if agent_folder.is_link(row["agent"]):
                raise DeployError(LINKED_AGENT_FOLDER) from e
            raise
        try:
            changed = written is not None and sha != written.tree_sha
            if changed and approve_as and not consent_refused:
                consent_refused = FOLDER_CHANGED
            approved = task_store.app_actions_approved(row)
            gains = await asyncio.to_thread(releases.adds_server, row, releases.app_release_dir(row) / str(n),
                                            live_serves)
            # No server goes live before a person said yes: on the card, or by a
            # template consent whose tree this cut is, on a copy that runs a
            # release only when its dialog showed the server. A refused consent
            # leaves the manifest waiting anyway.
            covered = bool(approve_as and consent_tree) and await asyncio.to_thread(
                releases.code_sha, releases.app_release_dir(row) / str(n)) == consent_tree
            judged = not covered or (bool(row.get("release_path")) and not consent_server)
            # The app's secrets reaching a program no person approved with
            # them (``releases.secrets_reason``): such a release waits for a
            # manager of the agent whatever the switch says, unless a consent
            # covers it, and a consent stands for it only while its person
            # still decides the app (``outside_reach.decides``). Who is told
            # reads the answer alone, as the click and the card do.
            keys_reason = await asyncio.to_thread(
                releases.secrets_reason, row, releases.app_release_dir(row) / str(n), live_serves)
            if keys_reason and not judged and not await run_db(outside_reach.decides, approve_as, row):
                judged = True
            # The server is the answer's reason only where it decides.
            adds = judged and gains
            # A changed server of an app that holds secrets waits for a person
            # whatever the approval switch says (``releases.server_changes``).
            touched = [] if gains or not m.secrets_json else await asyncio.to_thread(
                releases.server_changes, row, releases.app_release_dir(row) / str(n))
            secret_server = judged and bool(touched)
            keyed = judged and bool(keys_reason)
            if gains and not adds:
                logger.info("App %s: release %d brings a server, the template consent of %s covers it",
                            slug, n, approve_as)
            if not cold:
                # The rendered check of the copy that ships:
                # a page that fails when loaded never goes live and
                # never parks for approval either; the release copy goes with it.
                from services.apps import app_render
                held = gains or keyed
                report = await app_render.render_tree(row, releases.app_release_dir(row) / str(n),
                                                      approved=approved and not held,
                                                      seed=app_render.seeds_live_data(row, m, held))
                if report.status == "hard":
                    await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(n))
                    await _restore_live_manifest(row)
                    return {"status": RESULT_REFUSED, "slug": slug, "app_id": row["id"],
                            "render": report.as_dict(), **lint}
                lint["render"] = report.as_dict()
            if consent_refused:
                lint["consent_refused"] = consent_refused
            # Secrets: a required secret without a value parks the
            # release like an unapproved manifest; the answer says which.
            from services.apps import app_secrets
            waiting = await asyncio.to_thread(app_secrets.waiting_reason, row)
            lowers = m.requires_approval is False and bool(row.get("deploy_requires_approval"))
            # A session built below its person's role sets nothing live that runs
            # later as the app's owner: a person approves its release.
            from services.apps.release_hold import waits_for_a_person
            below = waits_for_a_person(session_id)
            # An app that shows outside people a workspace folder: each release waits for a manager.
            manager = await run_db(outside_reach.needs_manager, row)
            if (bool(row.get("deploy_requires_approval")) or not approved or waiting or hold or adds or below
                    or manager or keyed or changed):
                row = await run_db(task_store.set_deploy_state, row["id"], deploy_state=task_store.DEPLOY_PENDING,
                                   pending_release=n) or row
                # One notification per waiting episode: a deploy that replaces a
                # copy already on the card tells the approver nothing new (else
                # three deploys in a row ring three times).
                keys = bool(keys_reason)
                # A replacing release is told again when its notice's floor
                # moved, either way: up, to the managers who now decide it;
                # down, to the editors, who were never told.
                floor = await asyncio.to_thread(notice_floor, row, waiting, manager=manager, lowers=lowers,
                                                keys=keys)
                shared_replace = bool(superseded) and not row.get("username")
                editors_anew = shared_replace and was_floor == roles.MANAGER and floor != roles.MANAGER
                managers_anew = shared_replace and was_floor != roles.MANAGER and floor == roles.MANAGER
                if not superseded or editors_anew or managers_anew:
                    try:
                        await _notify_pending(row, n, waiting, lowers=lowers, adds_server=adds, manager=manager,
                                              keys_reason=keys_reason, told=roles.MANAGER if editors_anew else "",
                                              folder_changed=changed)
                    except Exception:
                        logger.exception("App %s: pending-release notification failed", slug)
                if lowers:
                    lint = {**lint, "lowers_approval": True, "reason": LOWERS_APPROVAL}
                if adds:
                    lint = {**lint, "adds_server": True}
                if secret_server:
                    lint = {**lint, "server_changed": touched}
                if keys:
                    lint = {**lint, "brings_secrets": True, "secrets_reason": keys_reason}
                if below:
                    lint = {**lint, "below_role": True}
                if changed:
                    lint = {**lint, "folder_changed": True}
                return {"status": RESULT_PENDING_APPROVAL, "app_id": row["id"], "release": n,
                        "manifest_changed": not approved, "live_release": releases.current_number(row),
                        "superseded": superseded, "waiting": waiting, "manager_approves": manager, **lint}
            return {**await go_live(row, n, start=not cold), "superseded": superseded, **lint}
        except BaseException:
            # An exit after the cut that neither parked nor took the copy live
            # leaves no numbered copy behind (a failed start already took it).
            await asyncio.shield(_drop_cut_copy(row["id"], n))
            raise


async def _drop_cut_copy(app_id: str, n: int) -> None:
    """Remove release ``n`` of the app when it is neither the waiting copy nor
    the live one: a copy a deploy cut and never took further. Never raises."""
    try:
        row = await run_db(task_store.get_app, app_id)
        if row and n not in (int(row.get("pending_release") or 0), releases.current_number(row)):
            await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(n))
    except Exception:
        logger.exception("App %s: the copy of release %d a deploy cut was not removed", app_id, n)


async def approve_pending(row: dict, approver_sub: str, expect_sig: str | None = None,
                          expect_release: int | None = None, expect_sha: str | None = None) -> dict:
    """Approve the pending release (the human route): the manifest it
    carries becomes the approved one in the same step, then it goes live.
    ``expect_sig`` / ``expect_release`` name what the person was shown (the
    card's body; by default the row the caller judged). The row is read
    again under the deploy lock: a deploy that replaced the waiting copy or
    its manifest meanwhile refuses the click instead of riding it.
    ``expect_sha`` is the waiting copy's tree hash the card showed: a number
    is handed out again after a reject, so the pair alone may name another
    copy. A click without it (an older tab) is judged as before."""
    if expect_sig is None:
        expect_sig = task_store.manifest_sig(row)
    if expect_release is None:
        expect_release = int(row.get("pending_release") or 0)
    async with _deploy_lock(row["id"]):
        row = await run_db(task_store.get_app, row["id"])
        if row is None:
            raise DeployError("the app is gone")
        n = int(row.get("pending_release") or 0)
        if not n:
            raise DeployError("no release is waiting for approval")
        if n != expect_release or task_store.manifest_sig(row) != expect_sig:
            raise DeployError("The release changed since you opened it. Review it again.")
        if expect_sha is not None and await asyncio.to_thread(
                releases.tree_sha, releases.app_release_dir(row) / str(n)) != expect_sha:
            raise DeployError("The release changed since you opened it. Review it again.")
        # A required secret without a value: the click sets nothing live
        # and approves nothing — the card says what to set first.
        from services.apps import app_secrets
        waiting = await asyncio.to_thread(app_secrets.waiting_reason, row)
        if waiting:
            raise DeployError(app_secrets.waiting_refusal(row, waiting))
        # A release that turns the switch off lowers
        # it once it is live, and only then: a release that fails to start
        # leaves the switch on for the next deploy.
        lowers = bool(row.get("deploy_requires_approval")) and await asyncio.to_thread(
            release_lowers_approval, row, n)
        gains = await asyncio.to_thread(releases.adds_server, row, releases.app_release_dir(row) / str(n))
        if task_store.app_kind_of(row).serves_tree and not await asyncio.to_thread(
                outside_reach.copy_is_row, row, releases.app_release_dir(row) / str(n)):
            raise DeployError(outside_reach.COPY_NOT_CARD)
        keys = await asyncio.to_thread(releases.brings_secrets, row, releases.app_release_dir(row) / str(n))
        from services.mcp import outside_picks
        refused = await run_db(outside_picks.approval_refusal, row, approver_sub, lowers, keys)
        if refused:
            raise DeployError(refused)
        # The approval records the person's role; a manager's yes to a
        # manifest an editor approved raises it (a team app's scripts wait
        # for one), and nothing lowers it.
        from auth.providers import effective_role_of
        role = await run_db(effective_role_of, approver_sub, row["agent"])
        if not task_store.app_actions_approved(row) or (
                roles.can_manage(role) and not roles.can_manage(row.get("approved_role"))):
            if not await run_db(task_store.approve_app_actions, row["id"], expect_sig, approver_sub,
                                approved_role=role):
                raise DeployError("The release changed since you opened it. Review it again.")
            row = await run_db(task_store.get_app, row["id"]) or row
        opens = await run_db(outside_reach.opening, row)
        out = await go_live(row, n)
        if opens:
            await run_db(outside_reach.tell_opened, row, opens)
        if gains:
            logger.info("App %s: release %d brings a server, approved by %s", row.get("slug"), n, approver_sub)
        await run_db(outside_picks.app_released, row)
        if lowers:
            await run_db(task_store.set_deploy_state, row["id"], requires_approval=False)
            logger.info("App %s: approval turned off by the approval of release %d", row.get("slug"), n)
        if row.get("follows"):
            # A copy's task prompts the source's release brought change now.
            from services.apps import app_follow  # app_follow imports this module
            kept = await app_follow.on_live(row, n, approver_sub)
            if kept:
                out = {**out, "kept_prompts": kept}
        return out


def release_lowers_approval(row: dict, n: int) -> bool:
    """Whether release ``n``'s own app.json turns the per-app switch off. The
    copy is the platform's (the deploy wrote it into the release tree) and it
    is the code that goes live, so its word is the release's; anything that
    cannot be read lowers nothing. Synchronous."""
    try:
        doc = read_app_json(releases.app_release_dir(row) / str(n))
    except DeployError:
        return False
    return doc.get("deploy_requires_approval") is False


async def _restore_live_manifest(row: dict) -> dict:
    """Put the live release's manifest back on the row: the deploy wrote the
    new one before anything was decided, and a rejected or refused release
    must not leave it there — it would void the approval of the release
    that keeps serving and put a manifest no release carries on the card.
    An approved new manifest stays (its signature is the stored one)."""
    if task_store.app_actions_approved(row):
        return row
    try:
        live = await asyncio.to_thread(releases.live_release_dir, row)
    except releases.ReleaseDamaged:
        live = None
    if live is None:
        return row
    try:
        m = await asyncio.to_thread(_manifest_of, live, row)
    except DeployError:
        return row
    return await run_db(task_store.upsert_app, row["agent"], row.get("username") or "",
                        row.get("owner_sub"), row["slug"], actions_json=m.actions_json,
                        blocks=m.blocks()) or row


def _manifest_of(release_dir: Path, row: dict) -> Manifest:
    """A release's own manifest, validated (the step check spawns a parser:
    a worker thread's job, never the loop's). Synchronous."""
    return validate_app_json(read_app_json(release_dir), row["agent"],
                             shared=not row.get("username"), source_dir=release_dir)


async def reject_pending(row: dict) -> dict:
    """Remove the pending copy and put the live release's manifest back on
    the row (the deploy had written the new one)."""
    n = int(row.get("pending_release") or 0)
    if not n:
        raise DeployError("no release is waiting for approval")
    async with _deploy_lock(row["id"]):
        tree = await asyncio.to_thread(releases.tree_sha, releases.app_release_dir(row) / str(n))
        await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(n))
        row = await run_db(task_store.set_deploy_state, row["id"], deploy_state=task_store.DEPLOY_IDLE,
                           pending_release=0) or row
        row = await _restore_live_manifest(row)
        # A release another agent's app put here had replaced the working
        # folder before anything was decided: put the live files back.
        from services.apps import app_follow
        warning = await app_follow.on_rejected(row, n, tree)
        return {"status": RESULT_REJECTED, "app_id": row["id"], "release": n,
                **({"warning": warning} if warning else {})}


async def rollback_folder(row: dict, *, by_person: bool, by_sub: str = "") -> dict:
    """Serve the previous release again with the database as it was before
    the current one went live (the caller holds the deploy lock); the
    current database is snapshotted first so nothing is lost for good.
    ``by_person`` is the menu's Roll back: the agent's ``rollback_app``
    never brings back a server the live release has not, and never takes
    the app's secrets to another program (``releases.secrets_reason``): it
    tells the person to use the app's menu. ``by_sub``: the menu's person,
    who takes such a roll back only when they decide the app's releases
    (``outside_reach.manager_refusal``, the roll back's sentence)."""
    row = await run_db(task_store.get_app, row["id"]) or row
    if int(row.get("pending_release") or 0):
        raise DeployError("a release is waiting for approval. Approve or reject it first")
    cur = releases.current_number(row)
    try:
        await asyncio.to_thread(releases.served, row)
    except releases.ReleaseDamaged as e:
        raise DeployError(releases.ROLL_BACK_DAMAGED) from e
    prev = releases.previous_number(row)
    if prev is None:
        raise DeployError("no previous release")
    if not by_person and await asyncio.to_thread(releases.rollback_adds_server, row):
        raise DeployError(ROLLBACK_ADDS_SERVER)
    prev_m = await asyncio.to_thread(_manifest_of, releases.app_release_dir(row) / str(prev), row)
    refused = await run_db(outside_reach.release_refusal, row, json.loads(prev_m.external_json or "{}"),
                           json.loads(prev_m.files_json or "{}"))
    if refused:
        raise DeployError(f"The release before this one cannot come back. {refused}")
    refused = await run_db(outside_reach.manager_refusal, {**row, **prev_m.blocks()}, by_sub, outside_reach.ROLL_BACK)
    if refused:
        raise DeployError(refused)
    if await asyncio.to_thread(releases.brings_secrets, row, releases.app_release_dir(row) / str(prev)):
        if not by_person:
            raise DeployError(ROLLBACK_KEYS.format(slug=row.get("slug") or "", app_id=row["id"]))
        refused = await run_db(outside_reach.manager_refusal, row, by_sub, outside_reach.ROLL_BACK,
                               needs=False, keys=True)
        if refused:
            raise DeployError(refused)
    try:
        await asyncio.to_thread(outside_reach.before_roll_back, row, prev,
                                {"actions": prev_m.actions_json, **prev_m.blocks()})
    except (OSError, releases.ReleaseDamaged) as e:
        raise DeployError("The roll back could not be recorded. Try again.") from e
    await app_supervisor.stop(row["id"], app_supervisor.LIVE)
    db = releases.app_data_dir(row) / "app.db"
    stamp = time.strftime("%Y%m%dT%H%M%S")
    snapshotted = await asyncio.to_thread(app_db.snapshot_db, row, releases.rollback_snapshot_path(row, stamp))
    await asyncio.to_thread(_prune_rollback_snapshots, row)
    before = releases.db_before_path(row, cur)
    restored = False
    if releases.is_plain_file(before.parent, before.name):
        await asyncio.to_thread(app_db.restore_db, before, db)
        restored = True
    rel, sha = await asyncio.to_thread(releases.point_to, row, prev)
    fresh = await run_db(task_store.set_app_release, row["id"], rel, sha) or row
    folders: dict | None = None
    # The manifest the previous release carries (read before the swap) is
    # the served one again; the handler schedules follow it (a departed
    # handler's cron stops).
    try:
        fresh = await run_db(task_store.upsert_app, fresh["agent"], fresh.get("username") or "",
                             fresh.get("owner_sub"), fresh["slug"], actions_json=prev_m.actions_json,
                             blocks=prev_m.blocks()) or fresh
        # An approved restored manifest makes its folders; one that waits
        # makes them at its approval.
        if app_folders.declares_folders(fresh):
            folders = await asyncio.to_thread(app_folders.ensure_created_dirs, fresh)
    except (DeployError, releases.ReleaseDamaged):
        logger.exception("App %s: the previous release's manifest did not read back", row.get("slug"))
    # Its manifest waits for approval again, and nothing opens to outside people until then.
    if not task_store.app_actions_approved(fresh):
        try:
            await _notify_pending(fresh, prev, manager=await run_db(outside_reach.needs_manager, fresh), again=True)
        except Exception:
            logger.exception("App %s: the roll back's approval notice failed", row.get("slug"))
    from services.apps import app_handlers
    try:
        await app_handlers.sync_rows(fresh)
    except Exception:
        logger.exception("App %s: handler rows out of step after rollback", row.get("slug"))
    from services.apps.audience import announce_deploy
    screens = await announce_deploy(fresh, prev, file_updated=False)
    logger.info("App rolled back: app=%s release=%d db_restored=%s snapshot=%s",
                row.get("slug"), prev, restored, snapshotted)
    return {"release": prev, "screens": screens, "db_restored": restored,
            "snapshot": f"rollback-{stamp}.sqlite" if snapshotted else "",
            **({"folders": folders} if folders is not None else {})}


async def cut_preview(row: dict, source_dir: Path) -> str:
    """Copy the working tree to the preview slot with its own data, seeded
    from the live database only when the copied code would go live on it
    without a person's review anyway (``app_render.seeds_live_data`` on the
    copy's own manifest: the preview starts on the row's approval alone,
    so it can run code nobody reviewed); returns the preview's tree hash."""
    from services.apps import app_render
    confine_to_scope(row["agent"], row.get("username") or "", source_dir)
    await app_supervisor.stop(row["id"], app_supervisor.PREVIEW)
    pd = releases.preview_dir(row)

    def _copy() -> str:
        releases.copy_tree(source_dir, pd, replace=True)
        if app_render.seeds_live_data(row, working_manifest(row, pd), releases.held_for_a_person(row, pd)):
            app_db.snapshot_db(row, pd / "data" / app_db.DB_NAME)
        return releases.tree_sha(pd)

    try:
        return await asyncio.to_thread(_copy)
    except releases.ReleaseInvalid as e:
        raise DeployError(str(e)) from e
    except safe_fs.SafeFsError as e:
        if agent_folder.is_link(row["agent"]):
            raise DeployError(LINKED_AGENT_FOLDER) from e
        raise


def live_reading(row: dict) -> dict:
    """What the live release's own ``app.json`` says of its keys, as the
    status and the settings show it: ``live_damaged`` when it cannot be read
    (the release runs with no secret and reaches no host,
    ``app_supervisor.start``), ``live_dropped`` with the entries today's
    rules leave out of it (``app_json.copy_declaration``), else nothing."""
    if not (row.get("release_path") and task_store.app_kind_of(row).may_serve):
        return {}
    decl = live_declaration(row)
    if decl is None:
        return {"live_damaged": True}
    return {"live_dropped": list(decl.dropped)} if decl.dropped else {}


def status(row: dict) -> dict:
    """What ``deploy_status`` and the dashboard card show."""
    pending = int(row.get("pending_release") or 0)
    out = {
        "deploy_state": row.get("deploy_state") or task_store.DEPLOY_IDLE,
        "release": releases.current_number(row),
        "pending_release": pending,
        "manifest_approved": task_store.app_actions_approved(row),
        "deploy_requires_approval": bool(row.get("deploy_requires_approval")),
        "deploying": _deploy_lock(row["id"]).locked(),
        **app_supervisor.status(row["id"]),
    }
    out.update(live_reading(row))
    # The last wakes, so a dead delivery is read here
    # without the database.
    from services.apps import app_handlers
    try:
        out["wakes"] = app_handlers.wakes(row)
    except psycopg.Error:
        out["wakes"] = []
    # Secrets: each declared name with whether it is set (never a
    # value), and why the release waits when a required one is not.
    from services.apps import app_secrets
    try:
        out["secrets"] = [{k: v for k, v in s.items()
                           if k in ("name", "required", "set", "declared", "sends_to", "env", "live_only")}
                          for s in app_secrets.status_for(row)]
        out["waiting"] = app_secrets.waiting_reason(row)
    except Exception:
        logger.exception("App %s: the secrets status failed", row.get("slug"))
        out["secrets"], out["waiting"] = [], ""
    if app_folders.declares_folders(row):
        out["folders"] = app_folders.folder_states(row)
    if pending:
        try:
            live = releases.live_release_dir(row)
        except releases.ReleaseDamaged:
            live = None
        out["changes"] = changed_files(live, releases.app_release_dir(row) / str(pending))
        out["pending_sha"] = releases.tree_sha(releases.app_release_dir(row) / str(pending))
        if releases.pending_adds_server(row):
            out["adds_server"] = True
        pending_dir = releases.app_release_dir(row) / str(pending)
        if releases.holds_secrets(pending_dir):
            touched = releases.server_changes(row, pending_dir)
            if touched:
                out["server_changed"] = touched
        reason = releases.secrets_reason(row, pending_dir)
        if reason:
            out["brings_secrets"] = True
            out["secrets_reason"] = reason
        if row.get("deploy_requires_approval") and release_lowers_approval(row, pending):
            out["lowers_approval"] = True
        sent = _sent_back(row, pending)
        if sent:
            out["sent_back"] = sent
    return out


def _sent_back(row: dict, pending: int) -> dict:
    """The copy that sent the waiting release back to this source, when the
    source's note names that release by its number and its tree (a number
    comes back after a rejection): ``{agent, agent_name}``, else {}."""
    from services.apps import app_follow  # app_follow imports this module
    note = app_follow._note(row)
    if not note or int(note.get("release") or 0) != pending:
        return {}
    if note.get("tree") != releases.tree_sha(releases.app_release_dir(row) / str(pending)):
        return {}
    copy = task_store.get_app(str(note.get("copy") or "")) or {}
    agent = copy.get("agent") or ""
    return {"agent": agent, "agent_name": app_follow._display(agent)} if agent else {}
