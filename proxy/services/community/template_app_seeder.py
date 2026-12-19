"""The copies of an agent's community catalog apps.

Each app an agent holds from the catalog has a record
(``storage/apps/db_catalog_apps.py``): a template carried it, a template named
it or a manager added it alone (``services/community/catalog_apps.py``). An
app of kind ``agent`` is one shared copy; one of kind ``user`` is one copy
PER MEMBER: the installer's copy at install, every later member's copy on
attach, from the seed source the install keeps at
``config/community/user-apps/<slug>/`` (a shared app's at
``config/community/apps/<slug>/``). Each copy is a cold deploy — the folder,
release 1, the row, no rendered check and no server start (the first open
starts it) — approved with the record's consent when that consent may cover
the copy (``admits``: the same signature, no owner-only surface, the copies
the consent's recorded reach names), else pending on the owner's card.

The attach hook runs in a worker thread at seven call sites; the deploy
pipeline lives on the loop. So the hook ENQUEUES and one loop-side worker
seeds, one copy at a time under a per-copy lock; the install path awaits
its own seeds so the envelope is complete. A failed seed tells the member
and the managers; a missing copy is enqueued again when the member's apps
list is next read. The shared apps of a template go through the same cold
deploy, once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import config
from auth import roles
from core import layout
from services.apps import app_deploy, app_lint
from services.community import template_sig
from services.community.community_agent_template_store import (
    AppItem,
    CommunityAgentTemplate,
    app_item_from_dict,
    available_visibilities,
)
from storage import database as task_store
from storage.agents import agent_store
from storage.apps import db_catalog_apps
from storage.pg import run_db

if TYPE_CHECKING:
    from services.community.catalog_trust import Checked

logger = logging.getLogger("otodock.community-agent-installer")

SEED_SUBDIR = ("config", "community", "user-apps")
# What a seed of one copy answers (``seed_shared_copy``, ``seed_user_copy``).
SEEDED, PENDING, FAILED = "seeded", "pending", "failed"
SHARED_SEED_SUBDIR = ("config", "community", "apps")
# The mark of an app a manager added alone: no template slug holds a colon.
LONE_MARK = "app:"
HEAL_INTERVAL_S = 60.0

_loop: asyncio.AbstractEventLoop | None = None
_queue: asyncio.Queue | None = None
_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
_healed: dict[tuple[str, str], float] = {}
# (agent, owner_sub, slug) → the failure the people were told of: a copy
# that keeps failing (the heal retries it every minute) is told once per
# reason, and forgotten when it lands.
_failure_told: dict[tuple[str, str, str], str] = {}


def install(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Startup: the queue on the loop; its worker is the boot's job
    ``template-app-seeder`` (``drain``)."""
    global _loop, _queue
    _loop = loop or asyncio.get_running_loop()
    _queue = asyncio.Queue()


def queue_ready() -> bool:
    """Whether ``install`` made the queue the worker drains."""
    return _queue is not None


def mark_of(record: dict) -> str:
    """What a copy's ``template_ref`` and its seeded tasks' and triggers'
    ``community_template`` name: the template that brought the app, else
    ``app:<entry>`` for an app a manager added alone."""
    return str(record.get("template") or "") or f"{LONE_MARK}{record.get('entry') or ''}"


def _origin(record: dict) -> tuple[str, str]:
    """Where a seeded copy's code came from: its mark and the version."""
    return mark_of(record), str(record.get("version") or "")


def agent_kinds(row: dict) -> set[str]:
    """The kinds of app an agent's mode takes: a shared space takes the
    team's apps, personal spaces the apps of each member."""
    return set(available_visibilities(bool(row.get("collaborative", True)), row.get("default_scope") or "user"))


def item_of(record: dict) -> AppItem:
    """The item an agent's record of a catalog app holds."""
    item = app_item_from_dict(dict(record.get("item") or {}), str(record.get("kind") or ""))
    item.slug = item.slug or str(record.get("slug") or "")
    return item


def template_ref(template_slug: str, slug: str) -> str:
    return f"{template_slug}:{slug}"


def seed_source_dir(agent: str, slug: str, kind: str) -> Path:
    """The stored copy of a catalog app on an agent: one folder for each
    member's copies to be cut from, and one for a shared app."""
    sub = SEED_SUBDIR if kind == db_catalog_apps.KIND_USER else SHARED_SEED_SUBDIR
    return config.get_agent_dir(agent).joinpath(*sub) / slug


class LinkedPath(ValueError):
    """A path the template machinery would reach through a symlink."""


def unlinked(path: Path, root: Path) -> bool:
    """True when ``path`` lies inside ``root`` with no symlink on the way,
    ``path`` itself included (it need not exist yet)."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    return os.path.realpath(path) == os.path.join(os.path.realpath(root), *rel.parts)


def guard(root: Path, path: Path) -> Path:
    """``path`` for a read or a write the template machinery makes itself
    under an agent's tree — never through a symlink, which a session can
    plant under ``/config`` (a manager's session writes there)."""
    if not unlinked(path, root):
        raise LinkedPath(f"{path} is reached through a link; it is not followed")
    return path


def write_seed_source(agent: str, item: AppItem) -> Path:
    """The stored copy of a catalog app, kept for later members, a restore
    and an update: the files a release takes (``walk_tree``: no dotfiles,
    no ``data/``, no ``node_modules``, no links), verbatim. The copy lives
    under ``/config``, which a manager's session writes, so it is removed
    and written beneath the agents tree (``safe_fs``): a link at or above
    it, or a template file turned into a link after the walk, is refused
    and never followed. A copy refused partway leaves no seed source behind."""
    from services.apps import releases
    from services.infra import safe_fs
    assert item.dir is not None
    files = releases.walk_tree(item.dir)
    dest = seed_source_dir(agent, item.slug, item.visibility)
    src_root, src_base = releases.tree_root(item.dir)
    dst_root, dst_base = releases.agents_rel(dest)
    safe_fs.rmtree_beneath(dst_root, dst_base, missing_ok=True)
    try:
        for rel, _path in files:
            safe_fs.copy_file_beneath(
                src_root, f"{src_base}/{rel}" if src_base else rel, dst_root, f"{dst_base}/{rel}",
                max_size=releases.MAX_RELEASE_FILE_BYTES, mode=releases.RELEASE_FILE_MODE, mkdirs=True)
    except BaseException:
        with contextlib.suppress(OSError):
            safe_fs.rmtree_beneath(dst_root, dst_base, missing_ok=True)
        raise
    return dest


def _blueprint(folder: Path) -> dict:
    """The folder's ``blueprint.json`` read without following a link; an
    absent or unreadable one is empty."""
    try:
        doc = json.loads(template_sig.read_file(folder, template_sig.BLUEPRINT_DOC).decode("utf-8")) or {}
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def waits_because(why: str, res: dict, username: str) -> str:
    """Why a seeded copy waits on its card: the consent's refusal, a key
    with no value, or a release with keys that a manager approves (the
    owner on a personal app), since the consent stands for it only while
    its person decides the app."""
    from services.apps import outside_reach
    found = why or str(res.get("consent_refused") or res.get("waiting") or "")
    if found or res.get("brings_secrets") is not True:
        return found
    return outside_reach.LOWERS_OWNER if username else outside_reach.LOWERS_MANAGER


def _refusal_reason(res: dict) -> str:
    """The sentences that refused the seed: the fail rows only, since the
    warnings (words, colours, a brand) would bury the one key that did."""
    return "; ".join(f.get("message", "") for f in res.get("findings") or []
                     if f.get("severity") == app_lint.FAIL) or "refused"


def blueprint_task_slugs(blueprint: dict | None) -> dict[str, dict]:
    """A blueprint's tasks by slug (the ``fire_task`` buttons' targets), a
    malformed entry left out: one reading for the install dialog and the
    folder check."""
    return {str(t.get("slug")): t for t in (blueprint or {}).get("tasks") or [] if isinstance(t, dict)}


def _blueprint_tasks(folder: Path) -> list[dict]:
    return list(_blueprint(folder).get("tasks") or [])


def _blueprint_triggers(folder: Path) -> list[dict]:
    return list(_blueprint(folder).get("triggers") or [])


# A membership removal pauses the copy's seeded triggers with this mark; a
# re-attach resumes exactly those (a pause the member set stays).
REMOVED_MARK = "paused: removed from the agent"


def pause_copy_triggers(app_id: str) -> int:
    from storage.automation import trigger_store
    n = 0
    for t in trigger_store.list_triggers_for_app(app_id):
        if not t.get("community_template") or not t.get("enabled"):
            continue
        trigger_store.set_trigger_enabled(t["id"], False)
        trigger_store.set_last_error(t["id"], REMOVED_MARK)
        n += 1
    return n


def resume_copy_triggers(app_id: str) -> int:
    from storage.automation import trigger_store
    n = 0
    for t in trigger_store.list_triggers_for_app(app_id):
        if t.get("enabled") or (t.get("last_error") or "") != REMOVED_MARK:
            continue
        trigger_store.set_trigger_enabled(t["id"], True)
        trigger_store.set_last_error(t["id"], "")
        n += 1
    return n


# ── the dialog ──────────────────────────────────────────────────────────────


def preview_shape(app_json: dict, visibility: str, blueprint: dict | None, *,
                  has_server: bool = False) -> dict:
    """A template app in the ``GET /v1/apps`` row shape BEFORE any row
    exists, for the install dialog's approval-card components: the raw
    manifest's blocks through the same parsers a stored row goes through,
    a ``fire_task`` button's task named from the blueprint, and whether its
    folder holds a server (the card's media line reads it), with the name
    a person reads for each tool a setup action grades (``graded_labels``).
    Nothing is approved, nothing is stored."""
    from services.apps import catalog, manifest as _mf
    from storage.apps.db_apps import MANIFEST_BLOCKS
    pseudo = {name: (json.dumps(app_json.get(name)) if app_json.get(name) not in (None, "", [], {}) else "")
              for name in (*MANIFEST_BLOCKS, "requires")}
    tasks = blueprint_task_slugs(blueprint)
    actions = []
    for a in app_json.get("actions") or []:
        if not isinstance(a, dict):
            continue
        a = dict(a)
        if a.get("type") == "fire_task" and a.get("task"):
            a["task_name"] = str(tasks.get(str(a["task"]), {}).get("description") or a["task"])
        actions.append(a)
    catalog.graded_labels(actions)
    steps = {name: {k: v for k, v in spec.items() if k in ("run", "timeout")}
             for name, spec in (app_json.get("steps") or {}).items() if isinstance(spec, dict)}
    return {
        "id": "", "slug": "", "title": str(app_json.get("title") or ""),
        "scope": "personal" if visibility == "user" else "shared", "pin_scope": "standing",
        "position": 0, "rel_path": "", "updated_at": "", "kind": task_store.APP_KIND_FOLDER,
        "has_server": has_server,
        "actions": actions, "actions_sig": "", "actions_approved": False, "approval_stale": False,
        "can_approve": False, "can_manage": False, "viewer_role": "viewer", "hidden_for_me": False,
        "files": _mf.parse_files(pseudo), "egress": _mf.parse_egress(pseudo),
        "handlers": _mf.parse_handlers(pseudo), "exports": _mf.parse_exports(pseudo),
        "bindings": _mf.parse_bindings(pseudo), "requires": _mf.parse_requires(pseudo),
        "manifest_empty": not actions and not any(pseudo[b] for b in MANIFEST_BLOCKS),
        "steps": steps, "secrets": [{**s, "set": False, "declared": True} for s in _mf.parse_secrets(pseudo)],
        "inbound": _mf.parse_inbound(pseudo), "external": _mf.parse_external(pseudo),
    }


def consent_lines(agent: str, template: CommunityAgentTemplate, old: CommunityAgentTemplate | None) -> dict:
    """The apps and checks of the new version the presser consents to, in
    the install dialog's shape, each marked new or changed against the
    installed version (an unchanged one needs no new consent), and an app
    marked ``adds_server`` when it has a server the installed version does
    not run (``_installed_runs_server``)."""
    from services.apps import app_sandbox
    from services.checks import words
    from services.community import community_checks
    from services.community.catalog_apps import _installed_runs_server
    old_apps = {a.slug: a for a in (old.apps if old else [])}
    old_checks = {c.name: c for c in (old.checks if old else [])}
    record = agent_store.get_community_template_data(agent) or {}
    apps = []
    for a in template.apps:
        assert a.dir is not None
        doc = json.loads((a.dir / template_sig.MANIFEST_DOC).read_text(encoding="utf-8"))
        bp = a.blueprint or None
        has_server = bool(app_sandbox.server_entry(a.dir))
        row = preview_shape(doc, a.visibility, bp, has_server=has_server)
        row["slug"] = a.slug
        prev = old_apps.get(a.slug)
        apps.append({
            "slug": a.slug, "title": a.title or a.slug, "visibility": a.visibility, "sig": a.sig,
            "owner_approval": a.owner_approval, "row": row,
            "adds_server": has_server and not _installed_runs_server(agent, a),
            "blueprint_tasks": [{"slug": str(t.get("slug") or ""), "description": str(t.get("description") or ""),
                                 "prompt": str(t.get("prompt") or "")}
                                for t in (bp or {}).get("tasks") or [] if isinstance(t, dict)],
            "blueprint_triggers": [{"slug": str(t.get("slug") or ""), "handler": str(t.get("handler") or ""),
                                    "description": str(t.get("description") or "")}
                                   for t in (bp or {}).get("triggers") or [] if isinstance(t, dict)],
            "change": "new" if prev is None else ("changed" if prev.sig != a.sig else "same"),
        })
    checks = []
    for c in template.checks:
        prev_check = old_checks.get(c.name)
        change = "new" if prev_check is None else ("changed" if prev_check.sig != c.sig else "same")
        if prev_check is not None:
            change = community_checks.asks_again(agent, record, c.name) or change
        checks.append({
            "name": c.name, "description": str(c.doc.get("description") or ""), "mandatory": c.mandatory,
            "applies": list(c.doc.get("applies") or []), "script": c.script_name or "", "sig": c.sig,
            "words": words.check_words(words.summary_of(c.doc)),
            "change": change,
        })
    return {"apps": apps, "checks": checks}


# ── consent ─────────────────────────────────────────────────────────────────


def record_consent(data: dict, template: CommunityAgentTemplate,
                   app_consent: dict[str, str] | None, check_consent: dict[str, str] | None,
                   consent_by: str, *, agent: str,
                   servers: list[str] | None = None, checked: Checked | None = None,
                   capped: bool = False) -> tuple[list[str], dict[str, dict]]:
    """The installer's consent: a check's goes into the persisted template
    record, an app's is returned for the app's own record
    (``catalog_apps.given_consent``, with the copies it reaches on
    ``agent``). Each counts only where the signature the caller rendered
    matches what the tarball holds. ``servers`` names the apps whose server
    the dialog showed: their entry says ``server`` when the app's folder
    holds one (``consent_reach``). ``checked`` and ``capped`` go to each
    app's reach (``catalog_apps.given_reach``): an update passes them, an
    install never does. Returns the names whose given signature
    did NOT match (they land pending or offered, never approved) and the
    apps' entries by slug. Synchronous: it reads the person's standing."""
    from services.community.catalog_apps import given_consent
    now = datetime.now(timezone.utc).isoformat()
    ignored: list[str] = []
    apps: dict[str, dict] = {}
    for item in template.apps:
        given = (app_consent or {}).get(item.slug)
        if not given or not consent_by:
            continue
        if given == item.sig:
            apps[item.slug] = given_consent(item, given, consent_by, server=item.slug in (servers or ()),
                                            agent=agent, checked=checked, capped=capped)
        else:
            ignored.append(f"app:{item.slug}")
    checks: dict[str, dict] = {}
    for c in template.checks:
        given = (check_consent or {}).get(c.name)
        if not given or not consent_by:
            continue
        if given == c.sig:
            checks[c.name] = {"sig": c.sig, "by": consent_by, "at": now}
        else:
            ignored.append(f"check:{c.name}")
    data["consent"] = {"checks": checks}
    return ignored, apps


def consent_entry(data: dict | None, kind: str, key: str) -> dict | None:
    entry = ((data or {}).get("consent") or {}).get(kind, {}).get(key)
    return entry if isinstance(entry, dict) else None


def admits(item: AppItem, entry: dict | None, agent: str, username: str,
           owner_sub: str | None, *, manifest: dict | None = None) -> tuple[str, str]:
    """Whose consent approves this copy: ``(sub, "")``, or ``("", why
    not)``. A per-user copy that does things only its owner may approve
    is admitted only when the consenting person IS the owner. A consent
    covers the copies its recorded reach names
    (``catalog_apps.given_reach``), whoever stands now: an admin's every
    copy, a team approver's the team's copy and their own, anyone else's
    their own copy alone. A consent that recorded no reach counts only
    while its person may still approve the copy. ``manifest`` is the
    ``app.json`` of the copy about to be imported (``matched_copy``): the
    owner's rule reads it as well as the record's mark, which an older
    record wrote under an older rule."""
    from services.apps.manifest import sub_can_approve_surface
    from services.community import catalog_trust
    from services.community.catalog_apps import (
        CONSENT_REACHES,
        REACH_CHECKED,
        REACH_EVERYONE,
        REACH_TEAM,
    )
    if entry is None:
        return "", "no consent was given for this app"
    by = str(entry.get("by") or "")
    if entry.get("sig") != item.sig or not by:
        return "", "the template changed since the consent was given"
    needs_owner = item.owner_approval or (manifest is not None and template_sig.needs_owner(manifest))
    if item.visibility == "user" and needs_owner and by != (owner_sub or ""):
        return "", "the owner approves this app on their own card"
    reach = entry.get("reach")
    if reach == REACH_CHECKED and not catalog_trust.still_trusted(str((entry.get("checked") or {}).get("key_id") or "")):
        reach = REACH_TEAM
    if reach in CONSENT_REACHES:
        own = bool(username) and by == (owner_sub or "")
        if reach in (REACH_EVERYONE, REACH_CHECKED) or own or (reach == REACH_TEAM and not username):
            return by, ""
        return "", "the person who consented could not approve this copy"
    if not sub_can_approve_surface(by, {"agent": agent, "username": username, "owner_sub": owner_sub}):
        return "", "the person who consented may no longer approve it"
    return by, ""


def copy_matches(item: AppItem, folder: Path) -> bool:
    """True when a stored copy of a template app (the per-user seed source,
    a new version kept beside an edited app) still hashes to the signature
    in the record — the one a consent names. The copies live under
    ``/config``, which a manager's session writes: a consent approves what
    its person was shown, never an edit made to the copy afterwards."""
    from services.apps import releases
    try:
        doc = json.loads(template_sig.read_file(folder, template_sig.MANIFEST_DOC).decode("utf-8"))
        try:
            blueprint = json.loads(template_sig.read_file(folder, template_sig.BLUEPRINT_DOC).decode("utf-8"))
        except FileNotFoundError:
            blueprint = {}
        tree = template_sig.tree_sha(folder, [rel for rel, _path in releases.walk_tree(folder)])
        sig = template_sig.template_app_sig(doc, blueprint or None, tree)
    except Exception:  # noqa: BLE001  # anything unreadable is not the consented copy
        return False
    return bool(item.sig) and sig == item.sig


def matched_copy(item: AppItem, source: Path) -> Path | None:
    """A private copy of the stored copy ``source`` that hashes to the
    item's signature, or None. The stored copy lives under ``/config``,
    which a manager's session writes, and a paired computer's file sync, so
    what a consent approves is read from this copy and never from ``source``
    again: the files ``walk_tree`` lists, each read beneath its root with no
    link followed and counted against the release's caps, into a fresh
    folder of the proxy's own, then hashed there (``copy_matches``). The
    caller removes it (``drop_copy``). Synchronous."""
    from core import agent_folder
    from services.apps import releases
    from services.infra import safe_fs
    if not item.sig:
        return None
    dest: Path | None = None
    try:
        private = tempfile.mkdtemp(prefix="catalog-copy-")
        dest = Path(private)
        src_root, src_base = agent_folder.beneath_agent(source)
        total = 0
        for rel, _path in releases.walk_tree(source):
            total += safe_fs.copy_file_beneath(
                os.fspath(src_root), f"{src_base}/{rel}", private, rel,
                max_size=releases.MAX_RELEASE_FILE_BYTES, mode=releases.RELEASE_FILE_MODE, mkdirs=True)
            if total > releases.MAX_RELEASE_BYTES:
                raise releases.ReleaseInvalid("the stored copy is larger than an app may be")
        if copy_matches(item, dest):
            return dest
    except Exception as exc:  # noqa: BLE001  # a copy that cannot be taken is not the consented copy
        logger.warning("catalog app %s: no private copy of its stored copy (%s: %s)",
                       item.slug, type(exc).__name__, exc)
    drop_copy(dest)
    return None


def copy_manifest(copy: Path | None) -> dict | None:
    """The ``app.json`` of a folder ``matched_copy`` answered, None for
    none. Synchronous."""
    if copy is None:
        return None
    try:
        doc = json.loads(template_sig.read_file(copy, template_sig.MANIFEST_DOC).decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def drop_copy(copy: Path | None) -> None:
    """Remove a folder ``matched_copy`` answered. Synchronous."""
    if copy is not None:
        shutil.rmtree(copy, ignore_errors=True)


COPY_CHANGED = "the template's stored copy of the app changed since the consent was given"


def consent_reach(item: AppItem | None, entry: dict | None, row: dict | None) -> dict:
    """What a recorded consent covers on one copy, handed to
    ``import_folder``: the tree it names (``consent_tree``), on which alone
    the consent lets a server go live with no card, and whether its dialog
    showed the app's server (``consent_server``): only then does it cover a
    server added to a copy that runs a release with none. An entry recorded
    before the dialogs said it covers a first copy alone, as it did. A copy
    its owner opted out of gets neither: its restore (the agent's
    ``pin_app``, or "Update this file") brings back an app the owner
    removed, so a server it brings waits on the card. ``entry`` is the
    consent the caller admitted (with none admitted, the deploy approves
    nothing and covers nothing). ``consent_recorded`` says the consent
    holds the reach it was given with (``admits``): its copy's targets are
    then judged alone, whoever its person is now."""
    from services.community.catalog_apps import CONSENT_REACHES
    if item is None or (row or {}).get("template_state") == "opted_out":
        return {"consent_tree": "", "consent_server": False, "consent_recorded": False}
    return {"consent_tree": item.tree_sha, "consent_server": (entry or {}).get("server") is True,
            "consent_recorded": (entry or {}).get("reach") in CONSENT_REACHES}


# ── seeding ─────────────────────────────────────────────────────────────────


def _lock(agent: str, username: str, slug: str) -> asyncio.Lock:
    return _locks.setdefault((agent, username, slug), asyncio.Lock())


async def seed_shared_copy(agent: str, item: AppItem, record: dict, *, hold: bool = False) -> tuple[str, str]:
    """The shared copy of one catalog app, through the cold deploy, from
    the folder the item was read from: ``("seeded" | "pending" | "failed",
    detail)``. ``record`` is the app's record as it stands or as the caller
    is about to write it (its mark, version and consent). ``hold`` parks
    the first release for a person, whatever the consent admits."""
    from services.apps import app_blueprints
    assert item.dir is not None
    entry = record.get("consent") or None
    by, why = await run_db(admits, item, entry, agent, "", None)
    try:
        res = await app_blueprints.import_folder(
            agent, "", None, item.slug, item.dir, template_slug=mark_of(record),
            tasks=list(item.blueprint.get("tasks") or []), cold=True, approve_as=by,
            **consent_reach(item, entry, None),
            template_ref=template_ref(mark_of(record), item.slug),
            triggers=list(item.blueprint.get("triggers") or []),
            origin=_origin(record), hold=hold)
    except Exception as e:
        logger.exception("catalog app %s: import failed", item.slug)
        return "failed", str(e)
    status = str(res.get("status") or "")
    if status == app_deploy.RESULT_REFUSED:
        return "failed", _refusal_reason(res)
    if res.get("app_id"):
        await asyncio.to_thread(write_lineage, str(res["app_id"]), item.sig, edited=res.get("folder_changed") is True)
    if status == app_deploy.RESULT_PENDING_APPROVAL:
        return "pending", waits_because(why, res, "")
    return "seeded", f"release {res.get('release')}"


# A catalog copy's lineage in ``pinned_apps.follows``: the signature of the
# version it took and its own release at that moment
# (services/apps/app_follow.py reads it through services/community/catalog_apps.py).
LINEAGE = "catalog"


def catalog_lineage(row: dict) -> dict | None:
    """The catalog lineage ``row`` keeps, None for none (or another kind)."""
    try:
        follow = json.loads(row.get("follows") or "")
    except (TypeError, ValueError):
        return None
    return follow if isinstance(follow, dict) and follow.get(LINEAGE) else None


def write_lineage(app_id: str, sig: str, *, edited: bool = False) -> None:
    """A catalog copy that took the version of signature ``sig``: its lineage
    at its highest release (a cut that waits for approval counts). A copy
    that stopped following, or follows another agent's app, keeps what it
    has. ``edited``: the copy's release is not the tree its import wrote, so
    it stands as a copy with changes of its own (at 0, its card offers the
    merge). Synchronous."""
    from services.apps import releases
    from storage.apps import db_apps
    row = task_store.get_app(app_id)
    if row is None:
        return
    held = catalog_lineage(row)
    if (row.get("follows") and held is None) or (held or {}).get("stopped"):
        return
    db_apps.set_follows(app_id, json.dumps(
        {LINEAGE: 1, "sig": sig, "copy_release": 0 if edited else releases.highest_number(row)}, sort_keys=True))


def member_records(records: list[dict], role: str) -> list[dict]:
    """The per-member apps a member with ``role`` gets on attach."""
    out = []
    for record in records:
        if record.get("kind") != db_catalog_apps.KIND_USER:
            continue
        item = item_of(record)
        if item.auto_create_for_new_users and (not item.roles or role in item.roles):
            out.append(record)
    return out


def enqueue(agent: str, owner_sub: str, slug: str) -> bool:
    """From any thread: one seed job for the worker. False when no worker
    runs (a test, the standalone scheduler) — the caller seeds directly or
    leaves it to the next heal."""
    if _loop is None or _queue is None or _loop.is_closed():
        return False
    _loop.call_soon_threadsafe(_queue.put_nowait, (agent, owner_sub, slug))
    return True


def enqueue_for_member(agent: str, owner_sub: str, role: str) -> int:
    """A member's copies of the agent's per-member catalog apps, queued.
    Synchronous: the attach hook runs in a worker thread."""
    count = 0
    for record in member_records(db_catalog_apps.list_for_agent(agent), role):
        if enqueue(agent, owner_sub, str(record["slug"])):
            count += 1
    return count


async def drain() -> None:
    """The worker: one seed job at a time, in the order queued."""
    assert _queue is not None
    while True:
        agent, owner_sub, slug = await _queue.get()
        try:
            status, detail = (await heal_shared_copy(agent, slug) if not owner_sub
                              else await seed_user_copy(agent, owner_sub, slug))
            logger.info("template app %s for %s on %s: %s %s", slug, owner_sub, agent, status, detail)
        except Exception:
            logger.exception("template app %s for %s on %s: seed crashed", slug, owner_sub, agent)
        finally:
            _queue.task_done()


async def heal_shared_copy(agent: str, slug: str) -> tuple[str, str]:
    """The team's copy of a catalog app brought back from its stored copy
    under the record's consent, when it has no row and no folder (a crash
    between the record and the copy, a copy deleted by hand)."""
    record = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
    source = seed_source_dir(agent, slug, db_catalog_apps.KIND_AGENT)
    if record is None or record.get("kind") != db_catalog_apps.KIND_AGENT or not source.is_dir():
        return "skipped", "the stored copy of the app is not on this install"
    if await asyncio.to_thread(task_store.get_app_by_slug, agent, "", slug) is not None \
            or (config.get_agent_dir(agent) / layout.WORKSPACE / "apps" / slug).is_dir():
        return "exists", "the team's copy is there"
    item = item_of(record)
    copy = await asyncio.to_thread(matched_copy, item, source)
    if copy is None:
        return "skipped", COPY_CHANGED
    item.dir = copy
    try:
        return await seed_shared_copy(agent, item, record)
    finally:
        await asyncio.to_thread(drop_copy, copy)


async def seed_user_copy(agent: str, owner_sub: str, slug: str, *,
                         record: dict | None = None, hold: bool = False) -> tuple[str, str]:
    """One member's copy of one per-member catalog app: ``("seeded" |
    "pending" | "exists" | "restored" | "kept" | "skipped" | "failed",
    detail)``. Idempotent: an existing row of this app gets its schedule
    rows checked and nothing else; a row the member made themselves, a
    folder without a row, an opted-out copy and a mode that offers no
    personal apps are left alone. ``record`` is the app's record as the
    caller is about to write it (a template update); otherwise the stored
    one is read. ``hold`` parks the first release for a person."""
    from services.apps import app_blueprints, app_handlers
    if record is None:
        record = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
    if not record:
        return "skipped", "the agent holds no catalog app of that name"
    if record.get("kind") != db_catalog_apps.KIND_USER:
        return "skipped", "the app is not one for each member"
    item = item_of(record)
    row = await asyncio.to_thread(agent_store.get_agent, agent)
    if not row:
        return "skipped", "no such agent"
    if db_catalog_apps.KIND_USER not in agent_kinds(row):
        return "skipped", "the agent's mode offers no personal apps"
    username = await asyncio.to_thread(task_store.get_username_by_sub, owner_sub) or ""
    if not username:
        return "skipped", "the member has no username"
    ref = template_ref(mark_of(record), slug)
    async with _lock(agent, username, slug):
        existing = await asyncio.to_thread(task_store.get_app_by_slug, agent, username, slug)
        agent_dir = config.get_agent_dir(agent)
        folder = layout.user_dir(agent_dir, username) / layout.WORKSPACE / "apps" / slug
        if existing is not None:
            if not existing.get("template_ref"):
                return "kept", "the member has an app of their own under that name"
            if existing.get("template_state") == "removed":
                fresh = await asyncio.to_thread(task_store.set_template_state, existing["id"], "",
                                                hidden=False) or existing
                await app_handlers.sync_rows(fresh)
                await asyncio.to_thread(resume_copy_triggers, existing["id"])
                return "restored", "back after a membership removal"
            if not existing.get("hidden"):
                await app_handlers.sync_rows(existing)
            return "exists", ("opted out" if existing.get("template_state") == "opted_out"
                              else "already seeded")
        if folder.is_dir():
            return "kept", "the member has a folder of their own under that name"
        source = seed_source_dir(agent, slug, db_catalog_apps.KIND_USER)
        if not source.is_dir():
            return "skipped", "the stored copy of the app is not on this install"
        entry = record.get("consent") or None
        copy = await asyncio.to_thread(matched_copy, item, source)
        try:
            manifest = await asyncio.to_thread(copy_manifest, copy)
            by, why = await run_db(admits, item, entry, agent, username, owner_sub, manifest=manifest)
            if by and copy is None:
                by, why = "", COPY_CHANGED
            read = copy or source
            try:
                res = await app_blueprints.import_folder(
                    agent, username, owner_sub, slug, read, template_slug=mark_of(record),
                    tasks=_blueprint_tasks(read), cold=True, approve_as=by, **consent_reach(item, entry, None),
                    template_ref=ref,
                    triggers=_blueprint_triggers(read), origin=_origin(record), hold=hold)
            except Exception as e:
                reason = str(e)
                logger.exception("template app %s for %s: seed failed", slug, username)
                await _notify_failed(agent, owner_sub, item, reason)
                return "failed", reason
        finally:
            await asyncio.to_thread(drop_copy, copy)
    status = str(res.get("status") or "")
    if status == app_deploy.RESULT_REFUSED:
        reason = _refusal_reason(res)
        await _notify_failed(agent, owner_sub, item, reason)
        return "failed", reason
    _failure_told.pop((agent, owner_sub, slug), None)
    if res.get("app_id"):
        await asyncio.to_thread(write_lineage, str(res["app_id"]), item.sig, edited=res.get("folder_changed") is True)
    await _notify_triggers_skipped(agent, owner_sub, item, res.get("triggers") or {})
    if status == app_deploy.RESULT_PENDING_APPROVAL:
        return "pending", waits_because(why, res, username)
    return "seeded", f"release {res.get('release')}"


async def restore(row: dict) -> dict:
    """The pin hook's restore of an opted-out or unpinned copy of a
    per-member catalog app: the row comes back from the stored copy through
    the same seed."""
    from services.apps import app_blueprints
    agent = row["agent"]
    slug = row["slug"]
    username = row.get("username") or ""
    record = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
    source = seed_source_dir(agent, slug, db_catalog_apps.KIND_USER) if username else None
    if record is None or record.get("kind") != db_catalog_apps.KIND_USER or source is None \
            or not source.is_dir():
        from fastapi import HTTPException
        raise HTTPException(status_code=400,
                            detail=f"the stored copy of '{slug}' is not on this install")
    item = item_of(record)
    entry = record.get("consent") or None
    copy = await asyncio.to_thread(matched_copy, item, source)
    try:
        manifest = await asyncio.to_thread(copy_manifest, copy)
        by, _why = await run_db(admits, item, entry, agent, username, row.get("owner_sub"), manifest=manifest)
        if copy is None:
            by = ""
        read = copy or source
        async with _lock(agent, username, slug):
            # The import's upsert clears the state and unhides the row itself;
            # an import that fails leaves the opt-out as it was.
            res = await app_blueprints.import_folder(
                agent, username, row.get("owner_sub"), slug, read, template_slug=mark_of(record),
                tasks=_blueprint_tasks(read), cold=True, approve_as=by, **consent_reach(item, entry, row),
                template_ref=row.get("template_ref") or template_ref(mark_of(record), slug),
                triggers=_blueprint_triggers(read), origin=_origin(record))
    finally:
        await asyncio.to_thread(drop_copy, copy)
    if res.get("app_id"):
        await asyncio.to_thread(resume_copy_triggers, str(res["app_id"]))
        await asyncio.to_thread(write_lineage, str(res["app_id"]), item.sig, edited=res.get("folder_changed") is True)
    res["restored"] = "brought back from the stored copy"
    return res


async def on_user_removed(agent: str, sub: str) -> int:
    """A membership removal: the member's template copies stop and hide,
    marked so a re-attach brings them back (an opt-out is not touched)."""
    from services.apps import app_lifecycle
    username = await asyncio.to_thread(task_store.get_username_by_sub, sub) or ""
    if not username:
        return 0
    rows = [r for r in await asyncio.to_thread(task_store.list_template_rows, agent, username)
            if r.get("template_state") != "opted_out"]
    await app_lifecycle.stop_rows(rows)
    for r in rows:
        await asyncio.to_thread(task_store.set_template_state, r["id"], "removed", hidden=True)
        await asyncio.to_thread(pause_copy_triggers, r["id"])
    return len(rows)


def heal_missing(agent: str, viewer_sub: str, username: str) -> int:
    """From the apps list: a member whose copy never landed (a crash
    mid-loop, a restore) gets it enqueued again, and so does the team's copy
    of an app that has a stored copy and no row and no folder, at most once
    a minute per viewer. Synchronous — the list route runs it off the loop."""
    if not username or not viewer_sub:
        return 0
    key = (agent, viewer_sub)
    now = time.monotonic()
    last = _healed.get(key)
    if last is not None and now - last < HEAL_INTERVAL_S:
        return 0
    _healed[key] = now
    records = db_catalog_apps.list_for_agent(agent)
    if not records:
        return 0
    # The row alone: an app names per-agent roles, never the platform one.
    role = roles.row_role(task_store.get_user_agent_roles(viewer_sub), agent)
    if not role:
        return 0
    count = 0
    for record in records:
        slug = str(record["slug"])
        if record.get("kind") != db_catalog_apps.KIND_AGENT or task_store.get_app_by_slug(agent, "", slug) is not None:
            continue
        # A team's copy installed under 2.0 has no stored copy until its
        # first update: nothing to heal from.
        if not seed_source_dir(agent, slug, db_catalog_apps.KIND_AGENT).is_dir():
            continue
        if (config.get_agent_dir(agent) / layout.WORKSPACE / "apps" / slug).is_dir():
            continue
        if enqueue(agent, "", slug):
            count += 1
    for record in member_records(records, role):
        slug = str(record["slug"])
        if task_store.get_app_by_slug(agent, username, slug) is not None:
            continue
        if (layout.user_dir(config.get_agent_dir(agent), username) / layout.WORKSPACE / "apps" / slug).is_dir():
            continue
        if enqueue(agent, viewer_sub, slug):
            count += 1
    return count


async def _notify_triggers_skipped(agent: str, owner_sub: str, item: AppItem, results: dict) -> None:
    """The copy landed, a trigger of its blueprint did not (a slug the
    member already uses): the member is told which, once per seed."""
    skipped = {slug: r for slug, r in results.items() if str(r).startswith("skipped")}
    if not skipped:
        return
    from services.notifications import notification_manager
    lines = "; ".join(f"'{slug}': {str(r)[len('skipped: '):] or r}" for slug, r in skipped.items())
    try:
        await notification_manager.fire_notification(
            f"{item.title or item.slug}: a trigger was not created",
            f"Your copy of the app is there, but not every trigger that comes with it: {lines}. "
            "Remove or rename yours on the Triggers tab and restore the app to get it.",
            severity="warning", scope="user", target=owner_sub, source="community_agent", source_id=agent)
    except Exception:
        logger.exception("template app %s: trigger notification to %s failed", item.slug, owner_sub)


async def _notify_failed(agent: str, owner_sub: str, item: AppItem, reason: str) -> None:
    from services.notifications import notification_manager
    from storage.identity import db_users
    key, told = (agent, owner_sub, item.slug), f"{item.sig}\n{reason}"
    if _failure_told.get(key) == told:
        return
    _failure_told[key] = told
    title = f"{item.title or item.slug} could not be set up for you"
    body = f"The app that comes with this agent was not deployed: {reason}"
    targets = {owner_sub}
    try:
        for u in await asyncio.to_thread(db_users.get_agent_users, agent):
            if roles.can_manage(u.get("agent_role")):
                targets.add(u["sub"])
    except Exception:
        logger.exception("template app %s: manager lookup failed", item.slug)
    for sub in targets:
        try:
            await notification_manager.fire_notification(
                title, body, severity="warning", scope="user", target=sub,
                source="community_agent", source_id=agent)
        except Exception:
            logger.exception("template app %s: notification to %s failed", item.slug, sub)
