"""What an app opens to an outside person: a link's visitor, or a caller on
the agent's line (SECURITY-DECISIONS 30).

An app's list is ``external.reach`` in the ``app.json`` of the release that
SERVES: the routes of its server a link's visitor may call (a socket on the
same names) and the keys of its state document a link's page reads. Beside
it, the buttons and the exported methods the app floors ``external``, whose
own owners judge them (``app_actions._run_action``,
``app_outside.check_outside_method``). The list is read from the live
release, never from a manifest that waits for approval: the deploy writes a
waiting manifest onto the row before anyone approves it, and a waiting
release must widen nothing. What cannot be read opens nothing.

A folder app whose live release declares no list serves no outside person:
its links answer as gone ones and its picks give a caller nothing, until a
release with a list is live. A single-file app has no ``app.json``, no
server and no files: its link reaches its page, its state document and its
floored buttons.

Every release of a folder app that reads a workspace folder (a folder
beyond the card's knowledge picks) and is open to outside people is a
manager's (:func:`manager_refusal`): its program decides what leaves those
folders on a listed route. A personal app reads its owner's own folders, and
opening a person's files to outside people is no manager's call, so such an
app takes no link at all.

Every road of a link and every outside call asks :func:`admit` or
:func:`outside_state` before the app is reached; ``tests/apps/
test_outside_reach.py`` walks the routes and fails on one that does neither
and is not named as reaching no app data.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from auth import roles
from auth.request_path import has_traversal
from storage.apps import db_apps

logger = logging.getLogger("otodock.apps")

# What the serving release opens.
LISTED = "listed"        # a list: its routes and keys, nothing else
NOLIST = "nolist"        # a readable app.json with no list: nothing
CLOSED = "closed"        # no live release, or one whose app.json cannot be read
ROLLED_BACK = "rolled_back"  # a roll back brought it back and nobody approved its manifest since
RECORD = "record"            # the record of a roll back cannot be read, until the next release goes live
FILE = "file"            # a single-file app

# The roads :func:`admit` judges.
CLIENT = "client"        # the live release's page and files, by its hash
ROUTE = "route"          # an API path or a socket path of the app's server
METHOD = "method"        # whether a floored method may answer at all (a pick is kept a moment)
MEDIA = "media"          # whether the platform makes a visitor an address for the app's media

MAX_ROUTES = 32
MAX_STATE_KEYS = 32
REACH_KEYS = ("routes", "state", "media")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.~-]+$")
STATE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SESSION_DAYS_DEFAULT = 30

# One sentence for every refusal: the routes answer it with their own 404.
NOT_OPEN = "not open to outside people"


# ── the list in app.json ────────────────────────────────────────────────────


def _route_problem(entry) -> str:
    """Why ``entry`` is not a route a list may name, "" when it is."""
    if not isinstance(entry, str) or not entry.startswith("/") or entry == "/":
        return "a route is a path of the app's own server, such as /slots, never / alone"
    segments = entry.strip("/").split("/")
    if entry.endswith("/") or any(not s for s in segments):
        return "a route has no empty part and no slash at its end"
    if has_traversal(entry) or any(not _SEGMENT_RE.match(s) for s in segments):
        return "a route is made of letters, digits and the marks . _ ~ -"
    if segments[0].startswith("_"):
        return "a route never starts with _, which marks the app's own endpoints"
    return ""


def validate_reach(block) -> tuple[dict | None, str]:
    """``external.reach``: ``{routes?: [path…], state?: [key…], media?:
    bool}``, at most 32 routes and keys, as ``(canonical block, "")`` or
    ``(None, the refusal)``. ``{}`` is a list that names nothing beyond the
    floored buttons and calls; ``media`` is kept only when true, so a list
    without it keeps the form it had."""
    if not isinstance(block, dict):
        return None, "external.reach must be an object with routes, state or media"
    extra = sorted(str(k) for k in block if k not in REACH_KEYS)
    if extra:
        return None, f"external.reach names {', '.join(extra)}: it holds routes, state and media alone"
    out: dict = {}
    routes = block.get("routes")
    if routes is not None:
        if not isinstance(routes, list) or len(routes) > MAX_ROUTES:
            return None, f"external.reach.routes must be a list of at most {MAX_ROUTES} paths"
        keep: list[str] = []
        for r in routes:
            why = _route_problem(r)
            if why:
                return None, f"external.reach.routes: {r!r}: {why}"
            if r not in keep:
                keep.append(r)
        out["routes"] = keep
    keys = block.get("state")
    if keys is not None:
        if not isinstance(keys, list) or len(keys) > MAX_STATE_KEYS:
            return None, f"external.reach.state must be a list of at most {MAX_STATE_KEYS} keys"
        names: list[str] = []
        for k in keys:
            if not isinstance(k, str) or not STATE_KEY_RE.match(k):
                return None, f"external.reach.state: {k!r} is not a key of the state document"
            if k not in names:
                names.append(k)
        out["state"] = names
    media = block.get("media")
    if media is not None and not isinstance(media, bool):
        return None, "external.reach.media is true or false"
    if media:
        out["media"] = True
    return out, ""


def under(path: str, entry: str) -> bool:
    """Whether ``path`` is ``entry``, ``entry`` with one slash at its end,
    or below it on whole segments. The one rule of a list's route and of a
    bot check's path; ``/`` is every path."""
    if entry == "/":
        return path.startswith("/")
    return path in (entry, entry + "/") or path.startswith(entry + "/")


def challenge_path(serving: Serving, path: str) -> bool:
    """Whether ``path`` (the app's own API path, a query cut off) is one the
    serving release marks for a bot check: the entry itself or below it."""
    p = path.split("?", 1)[0] or "/"
    return any(under(p, entry) for entry in serving.challenge)


# ── the serving release ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Serving:
    state: str
    routes: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    challenge: tuple[str, ...] = ()
    session_days: int = SESSION_DAYS_DEFAULT
    # The live release's own files block, as the row stores one.
    files: str = ""
    # The list names media: the platform makes a link's visitor an address
    # for the app's own media (SECURITY-DECISIONS 42).
    media: bool = False
    # A roll back brought this release back with a manifest nobody had
    # approved, and the signature of the manifest it carries ("" when it
    # has nothing to approve).
    rolled_back: bool = False
    sig: str = ""


_CACHE_MAX = 256
_cache: OrderedDict[str, tuple[str, Serving]] = OrderedDict()
_cache_lock = threading.Lock()


# The words a refused copy answers: the deploy's (the agent reads them) and
# the card's (a person reads them).
COPY_CHANGED = "app.json changed while the release was copied. Deploy again."
COPY_NOT_CARD = "This release's app.json is not the one the card shows. Reject it and ask the agent to deploy again."

# The faults of unreadable releases already named in the log, by app, hash and fault.
_warned: OrderedDict[tuple[str, str, str], None] = OrderedDict()


def _release_app_json(release_dir) -> dict:
    """A release's own app.json, its bytes checked against the release's own
    file list (``releases.read_release_file``). Raises ``ReleaseDamaged`` or
    ``DeployError``. Synchronous."""
    from services.apps import app_deploy, releases
    raw = releases.read_release_file(release_dir, "app.json")
    if raw is None:
        raise releases.ReleaseDamaged("app.json")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise app_deploy.DeployError(f"app.json is not valid JSON: {e}") from e
    if not isinstance(doc, dict):
        raise app_deploy.DeployError("app.json must be a JSON object")
    return doc


def copy_is_row(row: dict, release_dir) -> bool:
    """Whether the release copy in ``release_dir`` carries the manifest on
    ``row``: its own app.json, its bytes checked and validated as the deploy
    validates one, gives the row's signature. A release goes live only then,
    so the list that answers outside people is one a person approved.
    Synchronous."""
    from services.apps import app_deploy, releases
    try:
        carried = _carried(row, release_dir)
    except (releases.ReleaseDamaged, app_deploy.DeployError, OSError):
        return False
    return db_apps.manifest_sig(carried) == db_apps.manifest_sig(row)


def _carried(row: dict, release_dir, doc: dict | None = None) -> dict:
    """``row`` with the manifest the copy in ``release_dir`` carries (``doc``
    when the caller read it), validated as the deploy validates one. Raises
    ``ReleaseDamaged``, ``DeployError`` or ``OSError``. Synchronous."""
    from services.apps import app_deploy
    m = app_deploy.validate_app_json(doc if doc is not None else _release_app_json(release_dir), row["agent"],
                                     shared=not row.get("username"), source_dir=release_dir)
    return {**row, "actions": m.actions_json, **m.blocks()}


def _first_warning(row: dict, fault: str) -> bool:
    """Whether ``fault`` of the release that serves ``row`` is named in the
    log for the first time: a release that cannot be read, or its roll
    back's record, is named once, not at every ask, and each fault once."""
    key = (str(row.get("id") or ""), str(row.get("release_sha256") or ""), fault)
    with _cache_lock:
        told = key in _warned
        _warned[key] = None
        while len(_warned) > _CACHE_MAX:
            _warned.popitem(last=False)
    return not told


def _read_live(row: dict) -> Serving:
    """The live release's own ``external`` and ``files`` blocks, its bytes
    checked against the release, through the deploy's validators.
    Synchronous: reads the release's app.json."""
    from services.apps import app_deploy, app_folders, releases
    try:
        live = releases.live_release_dir(row)
        if live is None:
            return Serving(CLOSED)
        doc = _release_app_json(live)
        block = app_deploy.validate_external(doc.get("external"))
        declared = app_folders.validate_files(doc.get("files"), not row.get("username"))
        try:
            rolled = releases.current_number(row) in releases.rolled_back(row)
        except releases.ReleaseDamaged:
            if _first_warning(row, RECORD):
                logger.warning("App %s: the record of its roll back cannot be read, so it opens nothing to "
                               "outside people until its next release goes live", row.get("slug"))
            return Serving(RECORD)
        sig = ""
        if rolled:
            carried = _carried(row, live, doc)
            sig = "" if db_apps.canonical_manifest(carried) == "[]" else db_apps.manifest_sig(carried)
    except (releases.ReleaseDamaged, app_deploy.DeployError, OSError) as exc:
        if _first_warning(row, CLOSED):
            logger.warning("App %s: the live release's app.json cannot be read, so it opens nothing "
                           "to outside people: %s", row.get("slug"), exc)
        return Serving(CLOSED)
    reach = block.get("reach")
    challenge = tuple(block.get("challenge") or ())
    days = int(block.get("session_days") or SESSION_DAYS_DEFAULT)
    files = db_apps.canonical_actions_json(declared) if (declared["read"] or declared["write"]) else ""
    if reach is None:
        return Serving(NOLIST, challenge=challenge, session_days=days, files=files, rolled_back=rolled, sig=sig)
    return Serving(LISTED, routes=tuple(reach.get("routes") or ()), keys=tuple(reach.get("state") or ()),
                   challenge=challenge, session_days=days, files=files, rolled_back=rolled, sig=sig,
                   media=reach.get("media") is True)


def serving(row: dict) -> Serving:
    """What the release that serves ``row`` opens to an outside person.
    Read once per live release and kept by its hash, a release that could
    not be read never. A release a roll back brought back with a manifest
    nobody had approved opens nothing until the manifest approved on the
    row is its own, its folders still counted: a deploy, a waiting release,
    a reject and an import change nothing of it. Synchronous: call it off
    the loop."""
    if not db_apps.app_kind_of(row).serves_tree:
        return Serving(FILE)
    app_id = str(row.get("id") or "")
    sha = str(row.get("release_sha256") or "")
    with _cache_lock:
        hit = _cache.get(app_id)
        if hit is not None and hit[0] == sha:
            _cache.move_to_end(app_id)
            found = hit[1]
        else:
            found = None
    if found is None:
        found = _read_live(row)
        # A release that could not be read is read again at the next ask:
        # what failed may be passing.
        if found.state not in (CLOSED, RECORD):
            with _cache_lock:
                _cache[app_id] = (sha, found)
                _cache.move_to_end(app_id)
                while len(_cache) > _CACHE_MAX:
                    _cache.popitem(last=False)
    if found.rolled_back and found.sig and found.sig != (row.get("actions_approved_sig") or ""):
        return Serving(ROLLED_BACK, files=found.files)
    return found


def before_roll_back(row: dict, n: int, carried: dict) -> None:
    """Record, before ``row`` points at it, that release ``n`` a roll back
    brings back carries a manifest nobody approved (``carried``: its actions
    and blocks). Such a release opens nothing to outside people until a
    person approves it (:func:`serving`). Every number already recorded
    stays until the row has moved, so a roll back that stops leaves the
    release that serves as it was. Raises ``OSError`` or ``ReleaseDamaged``
    when the record cannot be read or written, and the roll back does not
    go on. Synchronous."""
    from services.apps import releases
    if not db_apps.app_actions_approved({**row, **carried}):
        releases.mark_rolled_back(row, releases.rolled_back(row) | {n})
    forget(str(row.get("id") or ""))


def approved_again(row: dict) -> None:
    """After a person approved ``row``'s manifest: when it is the manifest of
    the release a roll back brought back, that release answers outside
    people again, and the record of the roll back goes. Synchronous."""
    from services.apps import releases
    app_id = str(row.get("id") or "")
    forget(app_id)
    if not db_apps.app_kind_of(row).serves_tree:
        return
    live = _read_live(row)
    if live.rolled_back and (not live.sig or live.sig == (row.get("actions_approved_sig") or "")):
        try:
            releases.mark_rolled_back(row, releases.rolled_back(row) - {releases.current_number(row)})
        except (OSError, releases.ReleaseDamaged):
            logger.warning("App %s: the record of its roll back was not removed", row.get("slug"), exc_info=True)
    forget(app_id)


def went_live(row: dict) -> None:
    """A release went live on ``row``: no record of a roll back outlives it.
    Synchronous."""
    from services.apps import releases
    try:
        releases.mark_rolled_back(row, ())
    except OSError:
        logger.warning("App %s: the record of its roll back was not removed", row.get("slug"), exc_info=True)
    forget(str(row.get("id") or ""))


def forget(app_id: str = "") -> None:
    """Drop what is kept of ``app_id`` (every app with no id)."""
    with _cache_lock:
        if app_id:
            _cache.pop(app_id, None)
        else:
            _cache.clear()


# ── the roads ───────────────────────────────────────────────────────────────


def _route_admitted(found: Serving, path: str) -> bool:
    if found.state != LISTED:
        return False
    if (not path.startswith("/") or "//" in path or "?" in path or "#" in path or has_traversal(path)
            or path.lstrip("/").split("/", 1)[0].startswith("_")):
        return False
    return any(under(path, entry) for entry in found.routes)


def shut_by(row: dict, *, found: Serving | None = None) -> str:
    """"" while the release that serves ``row`` opens anything to outside
    people, else why it opens nothing: ``NOLIST`` (no list), ``CLOSED`` (no
    release that can be read), ``ROLLED_BACK`` (a roll back brought it
    back and nobody approved it since) or ``RECORD`` (the record of a roll
    back cannot be read). Every caller that decides what a serving state
    opens asks this or :func:`may_open`. Synchronous."""
    state = (found or serving(row)).state
    return state if state in (NOLIST, CLOSED, ROLLED_BACK, RECORD) else ""


def may_open(row: dict, step: str, *, found: Serving | None = None) -> bool:
    """Whether a new ``LINK`` or a new ``PICK`` may open ``row``: a link
    reaches a release with a list or a single-file app, a pick a release
    with a list. Synchronous."""
    state = (found or serving(row)).state
    return state in (LISTED, FILE) if step == LINK else state == LISTED


def admit(row: dict, road: str, target: str = "", *, found: Serving | None = None) -> str:
    """"" when ``road`` is open to an outside person on ``row``, else the
    one sentence of the refusal. ``CLIENT`` takes the release hash,
    ``ROUTE`` the path exactly as it is forwarded to the app's server,
    ``METHOD`` nothing (``check_outside_method`` judges the method's floor),
    ``MEDIA`` nothing (the list names media).
    A link's buttons ask no road: ``load_live_link`` answers an app that
    opens nothing as a gone link before any button, and ``_run_action``
    judges the floor. ``found`` is :func:`serving` when the caller has it.
    Synchronous: call it off the loop."""
    found = found or serving(row)
    if road == CLIENT:
        # Only a listed folder app's live release, by its hash: whatever
        # hash an app that opens nothing is asked for, the door refuses it
        # itself.
        open_ = found.state == LISTED and bool(target) and target == (row.get("release_sha256") or "")
    elif road == ROUTE:
        open_ = _route_admitted(found, target)
    elif road == METHOD:
        open_ = found.state == LISTED
    elif road == MEDIA:
        open_ = found.state == LISTED and found.media
    else:
        open_ = False
    return "" if open_ else NOT_OPEN


def outside_state(row: dict, doc, *, found: Serving | None = None) -> dict:
    """The part of the state document a link's page reads: the listed keys,
    the whole document for a single-file app, nothing otherwise.
    Synchronous."""
    found = found or serving(row)
    if not isinstance(doc, dict):
        return {}
    if found.state == FILE:
        return doc
    return {k: doc[k] for k in found.keys if k in doc}


# ── telling the app's writer ────────────────────────────────────────────────

_LOG_EVERY_S = 60.0
_LOG_PATH_MAX = 80
_refused: dict[str, tuple[float, int]] = {}
_refused_lock = threading.Lock()


def _log_line(app_id: str, path: str) -> str:
    """The line for a refused path, or "" while this minute's line is out:
    the count goes into the next one."""
    now = time.monotonic()
    with _refused_lock:
        last, count = _refused.get(app_id, (0.0, 0))
        count += 1
        if last and now - last < _LOG_EVERY_S:
            _refused[app_id] = (last, count)
            return ""
        _refused[app_id] = (now, 0)
    shown = path if (len(path) <= _LOG_PATH_MAX and not _route_problem(path.rstrip("/") or "/")) \
        else "a path with other characters"
    return (f"A visitor's call to {shown} was refused: the app's list does not name it "
            f"({count} refused since the last line). Add it to external.reach.routes if visitors "
            "should reach it.")


async def note_refused(row: dict, path: str) -> None:
    """One line in the app's own log per minute at most, so the agent that
    writes the app reads with ``app_logs`` that a visitor met a route its
    list does not name. A path is a visitor's text: it is named only when
    it is made of the route's characters and short."""
    from services.apps import app_supervisor
    line = _log_line(str(row.get("id") or ""), path)
    if not line:
        return
    try:
        await app_supervisor.append_log(row, f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {line}\n")
    except OSError:
        logger.debug("App %s: the refused-route line was not written", row.get("slug"), exc_info=True)


# ── what a release must carry ───────────────────────────────────────────────


def _reachers(row: dict) -> tuple[bool, bool]:
    """``(a link, a pick on a card)`` of ``row``: any link not revoked, live,
    expired or paused, since one re-dated or resumed opens the app again with
    no new choice by anyone. Synchronous."""
    from storage.agents import outside_store
    from storage.sharing import share_store
    app_id = str(row.get("id") or "")
    linked = any(s.get("scope") == share_store.EXTERNAL for s in share_store.list_target_shares("app", app_id))
    return linked, bool(outside_store.agents_with_app(app_id))


def reached(row: dict) -> bool:
    """Whether ``row`` is open to outside people at all: a link not revoked
    (live, ended or paused) or a pick. Synchronous."""
    return any(_reachers(row))


LINK_NEEDS_LIST = ("This app has a shared link, so it must say what visitors reach. Add external.reach to "
                   "app.json. List the routes of its server a visitor may call, and the keys of its state "
                   "document they may see.")
PICK_NEEDS_LIST = ("This app is open to external identities, so it must say what outside people reach. Add "
                   "external.reach to app.json. An app that only answers calls needs \"reach\": {}.")
LIST_TAKEN_AWAY = ("This release takes away the list of what outside people reach, and the app is open to "
                   "them. Put external.reach back in app.json, or stop its links and take it off the "
                   "External identities card first.")


def release_refusal(row: dict | None, external_block: dict, files_block: dict) -> str:
    """Why a release whose ``external`` and ``files`` blocks are
    ``external_block`` and ``files_block`` may not reach ``row``, "" when it
    may: a folder app that has a link or is picked on a card carries a list,
    and a personal app with a link names no folder. Called before anything
    is written. Synchronous."""
    if not row or not db_apps.app_kind_of(row).serves_tree:
        return ""
    if row.get("username") and _folders_of([{"files": json.dumps(files_block or {})}], ()) and _reachers(row)[0]:
        return f"{PERSONAL_NO_LINK} Stop the link first."
    if "reach" in (external_block or {}):
        return ""
    linked, picked = _reachers(row)
    if linked:
        return LINK_NEEDS_LIST
    if picked:
        return PICK_NEEDS_LIST
    return ""


def approval_problem(row: dict) -> str:
    """Why the manifest on ``row`` may not be approved, "" when it may: it
    has no list, the release that serves has one, and a link or a pick
    stands (a release deployed with no link, approved after one was made).
    Synchronous."""
    from services.apps import manifest as _mf
    if not db_apps.app_kind_of(row).serves_tree or _mf.parse_external(row)["reach"] is not None:
        return ""
    if serving(row).state != LISTED:
        return ""
    linked, picked = _reachers(row)
    return LIST_TAKEN_AWAY if (linked or picked) else ""


# ── a manager's step ────────────────────────────────────────────────────────

# The steps :func:`manager_refusal` judges.
RELEASE = "release"      # an approval of a release, a template's consent
ROLL_BACK = "roll back"  # the release before comes back
LINK = "link"            # a new link (also :func:`may_open`'s)
PICK = "pick"            # a new pick on the External identities card (:func:`may_open`)

_MANAGER_STEP = {
    RELEASE: "A manager of this agent approves each release of this app",
    ROLL_BACK: "A manager of this agent rolls this app back, from the app's menu",
    LINK: "A manager of this agent makes the links of this app",
}
_WHY_A_MANAGER = "This app can show files from your workspace or knowledge to people outside OtoDock."
PERSONAL_NO_LINK = "A personal app that uses your own files cannot have a shared link."
# A release that turns the app's approval switch off (``lowers``) or brings
# the app's secrets to a changed program (``keys``), as the people who may
# not approve it read it. Those who may read on their card what it does.
LOWERS_MANAGER = "A manager of this agent needs to approve this release."
LOWERS_OWNER = "The owner of this app needs to approve this release."
# A roll back that brings the app's secrets to another program, as the
# people who may not take it read it.
ROLL_BACK_MANAGER = "Only a manager of this agent can roll this app back."
ROLL_BACK_OWNER = "Only the owner of this app can roll it back."
MANAGER_WAITS = ("A manager of this agent approves each release. This app can show files from your workspace or "
                 "knowledge to people outside OtoDock.")
# The same, for an app whose manifests name no such folder: what counts is
# media a person copied into it.
MANAGER_WAITS_MEDIA = ("A manager of this agent approves each release. This app can show media it copied from your "
                       "workspace or knowledge to people outside OtoDock.")
# The managers' notice when an app first opens such a folder, by its title.
OPENED_NOTICE = "{title} is now open to people outside OtoDock"


def _folders_of(judged: list[dict], knowledge) -> tuple[str, ...]:
    """The folders the manifests of ``judged`` name beyond ``knowledge``, in
    their order and none twice."""
    from services.apps import app_folders
    found: list[str] = []
    for r in judged:
        found += [f for f in app_folders.folders_outside_picks(r, knowledge) if f not in found]
    return tuple(found)


def _held(row: dict):
    """The app's media as their record says (``app_media_store.held``), the
    record read once; nothing for an app with no folder of its own."""
    from services.apps import app_media_store
    return app_media_store.held(row) if db_apps.app_kind_of(row).serves_tree else app_media_store.Held()


def _media_held(row: dict, held=None) -> list[dict]:
    """The folders the app's own media came from, as a files block the rule
    reads like a manifest's (a record it cannot read is a folder no pick
    opens). ``held`` when the caller read the record already. Synchronous."""
    folders = (held if held is not None else _held(row)).folders
    return [{"files": json.dumps({"read": list(folders)})}] if folders else []


def _judged(row: dict, held=None) -> list[dict]:
    """The manifest on ``row``, the serving release's files block and the
    folders its media came from: a waiting release that drops a folder, or
    a reject that brings it back, changes nothing, and a copy counts until
    a person removes it."""
    files = serving(row).files
    return ([row, {"files": files}] if files else [row]) + _media_held(row, held)


def _reads_workspace(row: dict, held=None) -> tuple[str, ...]:
    """The folders ``row`` reads that outside people may not see unless a
    manager says so, none when none: for a shared app a folder beyond
    the card's knowledge picks, for a personal app any (its owner's own).
    The folders are read in memory before the picks are. Synchronous."""
    if not row or not db_apps.app_kind_of(row).serves_tree:
        return ()
    judged = _judged(row, held)
    folder = _folders_of(judged, ())
    if not folder or row.get("username"):
        return folder
    from services.mcp import outside_picks
    return _folders_of(judged, outside_picks.knowledge_of(row.get("agent") or ""))


def needs_manager(row: dict, held=None) -> bool:
    """Whether every release of ``row`` waits for a manager: it reads a
    workspace folder (:func:`_reads_workspace`) and is open to outside
    people (a link not revoked, or a pick). ``held``: the app's media when
    the caller read their record already. Synchronous."""
    from services.apps import app_folders
    if not row or not db_apps.app_kind_of(row).serves_tree:
        return False
    held = held if held is not None else _held(row)
    if not any(app_folders.folders_outside_picks(r, ()) for r in _judged(row, held)):
        return False
    return any(_reachers(row)) and bool(_reads_workspace(row, held))


def manager_waits(row: dict) -> str:
    """The managers' notice of a release that waits for one of them: the
    folders of a manifest, or only the media the app copied. Synchronous."""
    files = serving(row).files
    named = [row, {"files": files}] if files else [row]
    return MANAGER_WAITS if _folders_of(named, _knowledge(row)) else MANAGER_WAITS_MEDIA


def is_manager(who, row: dict) -> bool:
    """Whether ``who`` (a person's ``UserContext``, or a sub) is an admin or
    a manager of the app's agent. Synchronous."""
    from auth.providers import user_context_for_sub
    user = (user_context_for_sub(who) if who else None) if isinstance(who, str) else who
    return user is not None and (user.is_admin or user.can_manage_agent(row.get("agent") or ""))


def _owns(who, row: dict) -> bool:
    """Whether ``who`` is the owner of ``row``, a personal app."""
    sub = who if isinstance(who, str) else getattr(who, "sub", "")
    return bool(row.get("username") and sub and sub == row.get("owner_sub"))


def approver_role(*, needs: bool, lowers: bool, keys: bool = False, steps: bool = False) -> str:
    """Who may approve a waiting release: a manager of the agent (an admin
    too) when the release waits for one (``needs``, :func:`needs_manager`),
    turns the app's approval switch off (``lowers``), brings the app's
    secrets to a changed program (``keys``, ``releases.brings_secrets``) or
    hands its steps the agent's service accounts (``steps``,
    ``manifest.steps_need_manager``), else an editor. A personal app's owner
    approves its own. The release's notice asks this, and
    :func:`manager_refusal` refuses a click on the same facts (the steps'
    approval the card refuses, as the token would not reach the script)."""
    return roles.MANAGER if needs or lowers or keys or steps else roles.EDITOR


def decides(who, row: dict) -> bool:
    """Whether ``who`` takes the steps that are a manager's whatever else
    holds: an admin, a manager of the app's agent, or a personal app's
    owner. Synchronous."""
    return bool(who) and (is_manager(who, row) or _owns(who, row))


def manager_refusal(row: dict, who, step: str = RELEASE, *, needs: bool | None = None,
                    lowers: bool = False, keys: bool = False) -> str:
    """Why ``who`` (a ``UserContext`` or a sub) may not take ``step`` on
    ``row``, "" when they may: a release or a roll back of an app
    :func:`needs_manager` names (``needs`` when the caller has it), and a
    new link to one that reads a workspace folder, are a manager's. A
    personal app that reads its owner's folders takes no link and no release
    while it has one. A release that turns the app's approval switch off
    (``lowers``) or brings the app's secrets to a changed program (``keys``)
    is an admin's, a manager's or a personal app's owner's, whatever else
    holds. ``who`` "" is no person: the agent's own roll back, or a
    template's consent, which a manager's yes is not (the deploy lets a
    consent cover a release with keys only while its person still
    :func:`decides` the app). The floor is
    :func:`approver_role`'s, the role the release's notice reaches.
    Synchronous."""
    needs_now = bool(_reads_workspace(row)) if step == LINK else (needs_manager(row) if needs is None else needs)
    if approver_role(needs=needs_now, lowers=lowers, keys=keys) != roles.MANAGER:
        return ""
    if (lowers or keys) and not decides(who, row):
        if step == ROLL_BACK:
            return ROLL_BACK_OWNER if row.get("username") else ROLL_BACK_MANAGER
        return LOWERS_OWNER if row.get("username") else LOWERS_MANAGER
    if not needs_now:
        return ""
    if row.get("username"):
        return PERSONAL_NO_LINK if step == LINK else f"{PERSONAL_NO_LINK} Stop the link first."
    if who and is_manager(who, row):
        return ""
    return f"{_MANAGER_STEP[step]}. {_WHY_A_MANAGER}"


def _knowledge(row: dict) -> tuple[str, ...]:
    """The card's knowledge picks of ``row``'s agent (none count for a
    personal app, which reads its owner's folders)."""
    if row.get("username"):
        return ()
    from services.mcp import outside_picks
    return outside_picks.knowledge_of(row.get("agent") or "")


def _serving_reads(row: dict, knowledge) -> tuple[str, ...]:
    """The folders beyond ``knowledge`` the release that serves reads, and
    those its media came from, while it opens anything to outside people,
    none when none."""
    found = serving(row)
    if found.state != LISTED:
        return ()
    return _folders_of(([{"files": found.files}] if found.files else []) + _media_held(row), knowledge)


def opening(row: dict) -> tuple[str, ...]:
    """The folders that approving the manifest on ``row`` first lets outside
    people reach, none when none: the app is open to them, the manifest that
    goes live reads such a folder, and the release that serves now does not.
    Read while the release before still serves. Synchronous."""
    if not row or not db_apps.app_kind_of(row).serves_tree or not any(_reachers(row)):
        return ()
    knowledge = _knowledge(row)
    folders = _folders_of([row], knowledge)
    return () if not folders or _serving_reads(row, knowledge) else folders


def link_opens(row: dict) -> tuple[str, ...]:
    """The folders a first link or a first pick of ``row`` lets outside
    people reach, none when none: no link or pick stands yet, and the release
    that serves reads such a folder. Read before the link or the pick is
    made. Synchronous."""
    if not row or not db_apps.app_kind_of(row).serves_tree or any(_reachers(row)):
        return ()
    return _serving_reads(row, _knowledge(row))


def tell_opened(row: dict, folders: tuple[str, ...]) -> None:
    """Tell the agent's managers that ``row`` is now open to people outside
    OtoDock and can show them files from ``folders``. Synchronous, never
    raises: a notice that fails undoes nothing."""
    try:
        from services.cards.actions import joined
        from services.notifications import notification_manager
        title = row.get("title") or row.get("slug") or "An app"
        notification_manager.fire_from_thread(
            title=OPENED_NOTICE.format(title=title), severity="warning", scope="agent",
            target=row.get("agent") or "",
            agent_slug=row.get("agent") or "", source="platform", source_id=f"outside-folders/{row.get('id')}",
            audience=roles.MANAGER, href=f"/apps/{row.get('id')}",
            body=f"It can show them files from {joined(list(folders))}. A manager approves each release.",
        )
    except Exception:
        logger.exception("App %s: the managers were not told it opened a folder", row.get("slug"))


def card_external(row: dict, who) -> tuple[dict, str]:
    """The details answer's ``external`` for ``who`` (a ``UserContext``),
    and why they may not approve a release of ``row`` ("" when they may),
    the rule read once: the manifest's block, whether each release waits for
    a manager, whether a new link may open the app now (``outside_open``,
    the release that serves, as the link's own refusal reads it) and why it
    opens nothing (``outside_shut``, :func:`shut_by`). Synchronous."""
    from services.apps import app_deploy, manifest as _mf
    held = _held(row)
    needs = needs_manager(row, held)
    found = serving(row)
    ext = {**_mf.parse_external(row), "manager_approves": needs, "outside_open": may_open(row, LINK, found=found),
           "outside_shut": shut_by(row, found=found)}
    pending = int(row.get("pending_release") or 0)
    lowers = bool(pending and row.get("deploy_requires_approval")) and app_deploy.release_lowers_approval(row, pending)
    from services.apps import releases
    keys = releases.pending_brings_secrets(row)
    # The folders the app's own copies came from, how many and how large,
    # and whether its record can be read: the card's media lines and
    # "Remove all media" (the card's button and the menu's row).
    if held.folders:
        ext["media_from"] = [] if held.damaged else list(held.folders)
        ext["media_damaged"] = held.damaged
        ext["media_count"] = held.count
        ext["media_size"] = held.size
        ext["may_clear_media"] = decides(who, row)
    return ext, manager_refusal(row, who, needs=needs, lowers=lowers, keys=keys)
