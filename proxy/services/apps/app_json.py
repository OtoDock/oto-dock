"""What an app's ``app.json`` may say: the manifest's blocks and their caps,
read and checked the one way every deploy, check, import and template reads
them. ``validate_app_json`` turns a document into the ``Manifest`` a release
records; a refusal is a ``DeployError`` with its sentence.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import config
from auth import roles
from auth.path_policy import _path_under
from auth.request_path import has_traversal
from core import layout
from services.apps import (
    app_folders,
    manifest as _mf,
    outside_reach,
    releases,
)
from services.apps.slugs import APP_SLUG_RE
from services.infra import safe_fs
from storage import database as task_store

APP_JSON_MAX_BYTES = 96 * 1024   # the actions (manifest.MAX_MANIFEST_BYTES) and the other blocks
MAX_EGRESS_HOSTS = 16
MAX_FILE_PREFIXES = 8
_HOST_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# Segments a declared file prefix may never name.
NEVER_SEGMENTS = frozenset({".oauth", ".credentials", "app-releases", "app-data", "shares",
                            "externals", "data"})
ALLOWED_KEYS = frozenset({"title", "actions", "catalog", "files", "egress", "handlers", "exports",
                          "bindings", "requires", "steps", "secrets", "inbound", "external",
                          "deploy_requires_approval", "description"})
# External links: what a link may do — the public hosts the host
# page may open in a new tab, the app's own API paths whose non-GET calls
# from a link need a passed challenge, and the session cookie's lifetime.
MAX_EXTERNAL_LINKS = 16
MAX_CHALLENGE_PATHS = 16
CHALLENGE_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{0,199}$")
SESSION_DAYS_DEFAULT = 30
SESSION_DAYS_MAX = 365
# Inbound hooks: a public route per hook, verified by the platform
# with a declared secret and one of four schemes, then a delivery for the
# named handler — a fourth kind of wake, declared by the hook itself.
INBOUND_SCHEMES = ("stripe", "github", "hmac_sha256", "bearer")
MAX_INBOUND = 8
# Secrets: a declared secret is a name in the env-variable shape,
# a value a person sets later, never the agent. The names the runtime owns
# are refused so a declaration cannot shadow what the server is handed, and
# so are the loader and interpreter hooks: the env reaches the host-side
# launcher (python3, pasta, bwrap) before the sandbox exists.
SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SECRET_RESERVED_NAMES = frozenset({"PATH", "HOME", "TMPDIR", "LANG", "PORT", "NODE_ENV",
                                   "BASH_ENV", "ENV", "GCONV_PATH"})
SECRET_RESERVED_PREFIXES = ("OTODOCK_", "OTO_", "BUN_", "LD_", "DYLD_", "PYTHON")
SECRET_HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
SECRET_PREFIX_MAX_CHARS = 32
MAX_SECRETS = 16
# Handlers / Bindings: the names and caps of the three blocks.
HANDLER_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
EXPORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
APP_EVENT_RE = re.compile(r"^app:([a-z][a-z0-9_-]{0,39}):([a-z0-9][a-z0-9-]{0,63})$")
# Steps: a handler whose name appears in the `steps` block runs a
# script where the agent's sessions run instead of the server route; the
# event `step:<name>` wakes a server handler when that step finishes.
STEP_EVENT_RE = re.compile(r"^step:([a-z][a-z0-9_-]{0,39})$")
# The handler kind: a server handler subscribed to
# `check:<name>` is woken by that check to judge a turn (a synchronous
# POST, the verdict in the 2xx body). The check itself lives in the agent's
# config, so nothing here cross-checks the name.
CHECK_EVENT_RE = re.compile(r"^check:([a-z0-9][a-z0-9_-]{0,63})$")
STEP_RUN_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
STEP_NEVER_PREFIXES = ("client/", "server/", "data/")
MAX_STEPS = 16
STEP_TIMEOUT_DEFAULT_S = 60
STEP_TIMEOUT_MAX_S = 7200          # the session ceiling (config.CLAUDE_TIMEOUT)
STEP_SCRIPT_MAX_BYTES = 256 * 1024
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_HANDLERS = 16
MAX_EXPORTS_PER_KIND = 16
MAX_BINDINGS = 16
MAX_REQUIRES = 16
MAX_DESCRIPTION_CHARS = 200
# The platform events a handler may wake on; the last is personal apps only
# (deliveries are per user and never in the agent-scope slice).
PLATFORM_EVENTS = ("chat_created", "task_finished", "file_changed", "trigger_fired",
                   "notification_created",
                   # Checks: a chat's turn ended (the sessions feed), a check's
                   # verdict landed (the check_verdicts feed).
                   "turn_finished", "check_verdict")


class DeployError(Exception):
    """The deploy cannot proceed; the message is for the agent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def confine_to_scope(agent: str, username: str, path: Path) -> None:
    """Refuse a working folder, or a path in one, that leads out of its
    scope's workspace through a link. The joins are lexical, so a link a
    session planted at ``apps/<slug>`` (or above it) would have the deploy,
    the preview, the export or the import read or write another user's
    files, another agent's app or the platform's own."""
    root = (config.get_agent_dir(agent) / layout.scope_workspace(username)).resolve()
    if not _path_under(path.resolve(), root):
        raise DeployError(f"{path.name} is a link that leads out of the workspace — "
                          "make it a real folder")


@dataclass
class Manifest:
    title: str
    actions_json: str
    files_json: str
    egress_json: str
    requires_approval: bool | None
    handlers_json: str = ""
    exports_json: str = ""
    bindings_json: str = ""
    requires_json: str = ""
    steps_json: str = ""
    secrets_json: str = ""
    inbound_json: str = ""
    external_json: str = ""
    description: str = ""

    def blocks(self) -> dict[str, str]:
        """The column texts ``upsert_app`` writes (the signed blocks and
        ``requires``)."""
        return {"files": self.files_json, "egress": self.egress_json,
                "handlers": self.handlers_json, "exports": self.exports_json,
                "bindings": self.bindings_json, "requires": self.requires_json,
                "steps": self.steps_json, "secrets": self.secrets_json,
                "inbound": self.inbound_json, "external": self.external_json,
                "description": self.description}


def _description(value: object) -> str:
    """An app's description as stored: its first line, cut at
    ``MAX_DESCRIPTION_CHARS``. Never refused (a released app's longer one
    still deploys and rolls back); ``app_lint`` warns on it."""
    if not isinstance(value, str):
        return ""
    first = value.strip().splitlines()[0] if value.strip() else ""
    return " ".join(first.split())[:MAX_DESCRIPTION_CHARS]


# ── app.json ────────────────────────────────────────────────────────────────


def read_app_json(source_dir: Path) -> dict:
    """The folder's app.json, read as a regular file inside the tree without
    following a link (a refusal names the rule, never anything the link
    points at)."""
    try:
        raw = releases.read_tree_file(source_dir, "app.json", max_size=APP_JSON_MAX_BYTES)
    except safe_fs.FileTooLarge as exc:
        raise DeployError("app.json is larger than 32 KB") from exc
    except safe_fs.SymlinkRefused as exc:
        raise DeployError("symlink not allowed in an app: app.json") from exc
    except safe_fs.NotRegularFile as exc:
        raise DeployError("app.json is not a regular file") from exc
    except OSError as exc:
        raise DeployError("no app.json in the folder — a folder app needs one") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise DeployError(f"app.json is not valid JSON: {e}") from e
    if not isinstance(doc, dict):
        raise DeployError("app.json must be a JSON object")
    return doc


def require_entry_page(source_dir: Path) -> None:
    """``client/index.html`` must be a regular file in the tree, reached
    without a link (the link itself is never followed)."""
    try:
        root, base = releases.tree_root(source_dir)
        st = safe_fs.lstat_beneath(root, f"{base}/client/index.html" if base else "client/index.html")
    except (safe_fs.SymlinkRefused, safe_fs.EscapeRefused) as exc:
        raise DeployError("symlink not allowed in an app: client/index.html") from exc
    except OSError as exc:
        raise DeployError("client/index.html is missing (the page every viewer opens)") from exc
    if stat.S_ISLNK(st.st_mode):
        raise DeployError("symlink not allowed in an app: client/index.html")
    if not stat.S_ISREG(st.st_mode):
        raise DeployError("client/index.html is missing (the page every viewer opens)")


def install_host() -> str:
    """The host of the install's own public address, "" when none is set.
    An app reaches the platform through its own routes with its own token,
    never through egress: the egress route and the manifest both refuse it."""
    return (urlsplit("//" + config.get_platform_public_url()).hostname or "").rstrip(".")


def validate_egress(hosts) -> list[str]:
    """Hostnames or public IP addresses, no wildcards, no private ranges,
    and never the install's own name (``install_host``)."""
    out = _validate_public_hosts(hosts, "egress", MAX_EGRESS_HOSTS)
    own = install_host()
    if own and own in out:
        raise DeployError(f"egress host {own!r} is this install itself: the app reaches it through its "
                          "own routes, never through egress")
    return out


def _validate_public_hosts(hosts, what: str, cap: int) -> list[str]:
    if hosts is None:
        return []
    if not isinstance(hosts, list) or len(hosts) > cap:
        raise DeployError(f"{what} must be a list of at most {cap} hosts")
    out: list[str] = []
    for h in hosts:
        if not isinstance(h, str):
            raise DeployError(f"{what} hosts must be strings")
        host = h.strip().lower().rstrip(".")
        if not host or "*" in host or "/" in host or ":" in host and not host.count(":") > 1:
            raise DeployError(f"{what} host {h!r}: a hostname or an IP address, no port, no wildcard")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if not ip.is_global:
                raise DeployError(f"{what} host {h!r}: private, loopback and link-local addresses are never reachable")
        elif not _HOST_RE.match(host) or host in ("localhost",):
            raise DeployError(f"{what} host {h!r}: not a valid public hostname")
        if host not in out:
            out.append(host)
    return out


def validate_external(block) -> dict:
    """``{reach?: {…}, links?: [host…], challenge?: [path…], session_days?: n}``:
    what outside people reach (``outside_reach.validate_reach``), the public
    hosts the link's host page may open in a
    new tab (validated as ``egress`` — no wildcard, no private address), the
    app's own API paths whose non-GET calls from a link must carry a passed
    challenge while Turnstile is configured (whole segments, no dot
    segment; with a list, listed routes only), and the lifetime of the
    session cookie in days (1 to 365; 30 when absent). Keys present only
    when declared."""
    if block is None:
        return {}
    if not isinstance(block, dict) or any(k not in ("reach", "links", "challenge", "session_days") for k in block):
        raise DeployError("external must be an object with reach, links, challenge and/or session_days")
    out: dict = {}
    if "reach" in block:
        reach, why = outside_reach.validate_reach(block["reach"])
        if reach is None:
            raise DeployError(why)
        out["reach"] = reach
    links = _validate_public_hosts(block.get("links"), "external.links", MAX_EXTERNAL_LINKS)
    if links:
        out["links"] = links
    paths = block.get("challenge")
    if paths is not None:
        if not isinstance(paths, list) or len(paths) > MAX_CHALLENGE_PATHS:
            raise DeployError(f"external.challenge must be a list of at most {MAX_CHALLENGE_PATHS} paths")
        keep: list[str] = []
        for p in paths:
            if not isinstance(p, str) or not CHALLENGE_PATH_RE.match(p.strip()) \
                    or has_traversal(p.strip()):
                raise DeployError(f"external.challenge: {p!r} is not a path of the app's own API "
                                  "(for example /register)")
            path = p.strip().rstrip("/") or "/"
            if path not in keep:
                keep.append(path)
        if keep:
            out["challenge"] = keep
            routes = (out.get("reach") or {}).get("routes") or []
            off = [p for p in keep if "reach" in out and p != "/"
                   and not any(outside_reach.under(p, r) for r in routes)]
            if off:
                raise DeployError(f"external.challenge: {off[0]} is not a route outside people reach "
                                  "(add it to external.reach.routes)")
    days = block.get("session_days")
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= SESSION_DAYS_MAX:
            raise DeployError(f"external.session_days is whole days, 1 to {SESSION_DAYS_MAX}")
        out["session_days"] = int(days)
    return out


def _str_list(value, what: str, cap: int, pattern: re.Pattern | None = None,
              max_chars: int = 64) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > cap:
        raise DeployError(f"{what} must be a list of at most {cap} entries")
    out: list[str] = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise DeployError(f"{what}: entries must be non-empty strings")
        s = v.strip()
        if len(s) > max_chars or (pattern is not None and not pattern.match(s)):
            raise DeployError(f"{what}: {v!r} is not a valid name")
        if s not in out:
            out.append(s)
    return out


def validate_bindings(block) -> list[dict]:
    """``[{name, agent, app}]`` — the apps this one calls, by name.
    Shape only: the target is resolved at call time, so an
    app may declare a binding before its target exists."""
    if block is None:
        return []
    if not isinstance(block, list) or len(block) > MAX_BINDINGS:
        raise DeployError(f"bindings must be a list of at most {MAX_BINDINGS} entries")
    out: list[dict] = []
    seen: set[str] = set()
    for b in block:
        if not isinstance(b, dict) or set(b) != {"name", "agent", "app"}:
            raise DeployError("each binding is an object with name, agent and app")
        name, agent, app = (str(b.get(k) or "").strip() for k in ("name", "agent", "app"))
        if not HANDLER_NAME_RE.match(name):
            raise DeployError(f"binding {name!r}: not a valid name")
        if not AGENT_NAME_RE.fullmatch(agent) or not APP_SLUG_RE.fullmatch(app):
            raise DeployError(f"binding {name!r}: agent and app must be slugs")
        if name in seen:
            raise DeployError(f"binding {name!r} is declared twice")
        seen.add(name)
        out.append({"name": name, "agent": agent, "app": app})
    return out


def validate_exports(block) -> dict:
    """``{methods, snapshots, events}``, each ``{name: {description,
    min_role?}}``: what other apps may take from this
    one, with a one-line description so ``describe_app`` can say it."""
    if block is None:
        return {}
    if not isinstance(block, dict) or any(k not in ("methods", "snapshots", "events") for k in block):
        raise DeployError("exports must be an object with methods, snapshots and/or events")
    out: dict = {}
    for kind in ("methods", "snapshots", "events"):
        entries = block.get(kind)
        if entries is None:
            continue
        if not isinstance(entries, dict) or len(entries) > MAX_EXPORTS_PER_KIND:
            raise DeployError(f"exports.{kind} must be an object of at most {MAX_EXPORTS_PER_KIND} names")
        canon: dict = {}
        for name, spec in entries.items():
            if not isinstance(name, str) or not EXPORT_NAME_RE.match(name):
                raise DeployError(f"exports.{kind}: {name!r} is not a valid name")
            if not isinstance(spec, dict) or any(k not in ("description", "min_role") for k in spec):
                raise DeployError(f"exports.{kind}.{name}: an object with description and optional min_role")
            desc = str(spec.get("description") or "").strip()
            if not desc or len(desc) > MAX_DESCRIPTION_CHARS:
                raise DeployError(f"exports.{kind}.{name}: description required "
                                  f"(≤{MAX_DESCRIPTION_CHARS} chars)")
            entry: dict = {"description": desc}
            floor = spec.get("min_role")
            if floor is not None:
                if kind == "events":
                    raise DeployError(f"exports.events.{name}: events carry no min_role")
                if floor == _mf.OUTSIDE_FLOOR and kind != "methods":
                    raise DeployError(f"exports.{kind}.{name}: min_role external opens a method to "
                                      "outside people, and only a method can be one")
                if floor not in _mf.ACTION_ROLES and floor != _mf.OUTSIDE_FLOOR:
                    raise DeployError(f"exports.{kind}.{name}: min_role is viewer, contributor, "
                                      "editor, manager or external")
                # The default floor is every caller and is never stored, as
                # an action's.
                if floor != roles.VIEWER:
                    entry["min_role"] = floor
            canon[name] = entry
        if canon:
            out[kind] = canon
    return out


def validate_handlers(block, shared: bool, binding_names: set[str]) -> dict:
    """``{on_schedule: {name: {cron}}, on_trigger: [name…], on_event:
    {name: [event…]}}``. Names are unique across the
    three kinds (one ``/_handler/<name>`` each); a cron is checked by the
    tasks' own builder; an event is a platform event or
    ``app:<binding>:<name>`` over a declared binding."""
    if block is None:
        return {}
    if not isinstance(block, dict) or any(k not in ("on_schedule", "on_trigger", "on_event")
                                          for k in block):
        raise DeployError("handlers must be an object with on_schedule, on_trigger and/or on_event")
    out: dict = {}
    seen: set[str] = set()

    def _name(n) -> str:
        if not isinstance(n, str) or not HANDLER_NAME_RE.match(n):
            raise DeployError(f"handlers: {n!r} is not a valid handler name")
        if n in seen:
            raise DeployError(f"handlers: {n!r} is declared twice")
        seen.add(n)
        if len(seen) > MAX_HANDLERS:
            raise DeployError(f"at most {MAX_HANDLERS} handlers")
        return n

    sched = block.get("on_schedule")
    if sched is not None:
        if not isinstance(sched, dict):
            raise DeployError("handlers.on_schedule must be an object of name → {cron}")
        from zoneinfo import ZoneInfo

        from services.scheduler import scheduler_triggers
        canon: dict = {}
        for n, spec in sched.items():
            name = _name(n)
            cron = spec.get("cron") if isinstance(spec, dict) else None
            if not isinstance(spec, dict) or set(spec) != {"cron"} or not isinstance(cron, str):
                raise DeployError(f"handlers.on_schedule.{name}: an object with a cron string")
            try:
                scheduler_triggers.build_cron_trigger(cron.strip(), ZoneInfo("UTC"))
            except Exception as exc:
                raise DeployError(f"handlers.on_schedule.{name}: not a valid cron ({exc})") from exc
            canon[name] = {"cron": cron.strip()}
        if canon:
            out["on_schedule"] = canon
    trig = block.get("on_trigger")
    if trig is not None:
        if not isinstance(trig, list):
            raise DeployError("handlers.on_trigger must be a list of names")
        names = [_name(n) for n in trig]
        if names:
            out["on_trigger"] = names
    ev = block.get("on_event")
    if ev is not None:
        if not isinstance(ev, dict):
            raise DeployError("handlers.on_event must be an object of name → [events]")
        canon = {}
        for n, events in ev.items():
            name = _name(n)
            if not isinstance(events, list) or not events or len(events) > 16:
                raise DeployError(f"handlers.on_event.{name}: a list of one to sixteen events")
            keep: list[str] = []
            for e in events:
                if not isinstance(e, str):
                    raise DeployError(f"handlers.on_event.{name}: events are strings")
                m = APP_EVENT_RE.match(e)
                if m:
                    if m.group(1) not in binding_names:
                        raise DeployError(f"handlers.on_event.{name}: {e!r} names a binding "
                                          "the app does not declare")
                elif STEP_EVENT_RE.match(e):
                    pass    # the step it names is checked once the steps block is read
                elif CHECK_EVENT_RE.match(e):
                    pass    # a check's wake; the check is the manager's
                elif e not in PLATFORM_EVENTS:
                    raise DeployError(f"handlers.on_event.{name}: unknown event {e!r} "
                                      f"(platform events: {', '.join(PLATFORM_EVENTS)})")
                elif e == "notification_created" and shared:
                    raise DeployError(f"handlers.on_event.{name}: notification_created is for "
                                      "personal apps only (a shared app never sees an inbox)")
                if e not in keep:
                    keep.append(e)
            canon[name] = keep
        if canon:
            out["on_event"] = canon
    return out


def validate_step_run(run) -> str:
    """A step's script path: relative, inside the app folder, plain segments
    (no dot segment, no hidden file, no ``client/``, ``server/`` or
    ``data/``), so the release's own rules ship it and nothing else can be
    named."""
    if not isinstance(run, str) or not run.strip():
        raise DeployError("run must be a path under the app folder")
    run = run.strip()
    if run.startswith("/") or "\\" in run or "//" in run:
        raise DeployError(f"run {run!r}: a relative path with single slashes")
    parts = run.split("/")
    for seg in parts:
        if not STEP_RUN_SEGMENT_RE.match(seg):
            raise DeployError(f"run {run!r}: {seg!r} is not a plain file or folder name")
    if run == "app.json" or any(run.startswith(p) for p in STEP_NEVER_PREFIXES):
        raise DeployError(f"run {run!r}: a script lives beside client/ and server/, "
                          "for example scripts/<name>.sh")
    return run


def validate_steps(block, handler_names: set[str], source_dir: Path | None) -> dict:
    """``{name: {run, timeout, sha256}}``: the script a
    handler runs instead of the server route. ``name`` must be a declared
    handler; ``run`` a path under the app folder; ``timeout`` in seconds
    (default 60, at most two hours). With ``source_dir`` the script is read
    and its sha256 written into the block, so the signed manifest carries
    the content the approver saw; without it (a shape check before the
    folder exists) the hash is left out and the deploy adds it."""
    if block is None:
        return {}
    if not isinstance(block, dict) or len(block) > MAX_STEPS:
        raise DeployError(f"steps must be an object of at most {MAX_STEPS} handler names")
    out: dict = {}
    for name, spec in block.items():
        if not isinstance(name, str) or not HANDLER_NAME_RE.match(name):
            raise DeployError(f"steps: {name!r} is not a valid handler name")
        if name not in handler_names:
            raise DeployError(f"steps.{name}: not a declared handler (declare its wake under "
                              "handlers.on_schedule, on_trigger or on_event)")
        if not isinstance(spec, dict) or any(k not in ("run", "timeout") for k in spec):
            raise DeployError(f"steps.{name}: an object with run and optional timeout")
        try:
            run = validate_step_run(spec.get("run"))
        except DeployError as e:
            raise DeployError(f"steps.{name}: {e}") from e
        timeout = spec.get("timeout", STEP_TIMEOUT_DEFAULT_S)
        if isinstance(timeout, bool) or not isinstance(timeout, int) \
                or not 1 <= timeout <= STEP_TIMEOUT_MAX_S:
            raise DeployError(f"steps.{name}: timeout is whole seconds, 1 to {STEP_TIMEOUT_MAX_S}")
        entry: dict = {"run": run, "timeout": int(timeout)}
        if source_dir is not None:
            try:
                data = releases.read_tree_file(source_dir, run, max_size=STEP_SCRIPT_MAX_BYTES)
            except safe_fs.FileTooLarge as exc:
                raise DeployError(f"steps.{name}: {run} is larger than 256 KB") from exc
            except OSError as exc:
                raise DeployError(f"steps.{name}: {run} is not a file in the app folder") from exc
            problem = step_script_problem(data)
            if problem:
                raise DeployError(f"steps.{name}: {run} does not parse — {problem}")
            entry["sha256"] = hashlib.sha256(data).hexdigest()
        out[name] = entry
    return out


def step_script_problem(data: bytes) -> str:
    """The interpreter's own syntax pass over a step script — ``bash -n``,
    ``sh -n``, Python's parser — so a script that cannot parse is refused at
    the check and the deploy instead of dying at its first wake (a lone
    apostrophe inside ``${VAR:?…}`` shipped that way once). A script for
    another interpreter, or one this host lacks, is not checked. Nothing is
    executed: ``-n`` reads and stops."""
    import shlex
    import shutil
    import subprocess
    first = data.split(b"\n", 1)[0].strip()
    words: list[str] = []
    if first.startswith(b"#!"):
        try:
            words = shlex.split(first[2:].decode("utf-8", "replace"))
        except ValueError:
            return "the #! line does not parse"
    interp = words[0].rsplit("/", 1)[-1] if words else "sh"
    if interp == "env" and len(words) > 1:
        interp = words[1]
    if interp in ("bash", "sh", "dash", "zsh"):
        exe = shutil.which(interp)
        cmd = [exe, "-n"] if exe else None
    elif interp in ("python", "python3"):
        exe = shutil.which(interp)
        cmd = [exe, "-c", "import ast, sys; ast.parse(sys.stdin.read())"] if exe else None
    else:
        cmd = None
    if not cmd:
        return ""
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode == 0:
        return ""
    lines = [ln for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    return (lines[-1] if lines else f"{interp} exited {r.returncode}")[:200]


def validate_secrets(block, egress: list[str]) -> list[dict]:
    """``[{name, required?, description?, sends_to? | env?}]``:
    the names of the values a person sets after the deploy.
    ``sends_to`` (``{host, header, prefix?}``) names a declared egress host
    the platform adds the value to on the app's outbound calls — the value
    never enters the sandbox; ``env: true`` hands the value to the server's
    environment (the card says so in amber); neither means the platform
    alone uses it (an inbound hook's signing secret). A value is never in
    the manifest."""
    if block is None:
        return []
    if not isinstance(block, list) or len(block) > MAX_SECRETS:
        raise DeployError(f"secrets must be a list of at most {MAX_SECRETS} entries")
    out: list[dict] = []
    seen: set[str] = set()
    for entry in block:
        if not isinstance(entry, dict) or any(
                k not in ("name", "required", "description", "sends_to", "env") for k in entry):
            raise DeployError("secrets: each entry is an object with name, required, "
                              "description, and sends_to or env")
        name = entry.get("name")
        if not isinstance(name, str) or not SECRET_NAME_RE.match(name):
            raise DeployError(f"secrets: {name!r} is not a valid secret name "
                              "(UPPER_CASE, digits and underscores, 2 to 64 characters)")
        if name in SECRET_RESERVED_NAMES or name.startswith(SECRET_RESERVED_PREFIXES):
            raise DeployError(f"secrets: {name} is a name the runtime owns")
        if name in seen:
            raise DeployError(f"secrets: {name} is declared twice")
        seen.add(name)
        required = entry.get("required", False)
        if not isinstance(required, bool):
            raise DeployError(f"secrets.{name}: required must be true or false")
        desc = entry.get("description", "")
        if not isinstance(desc, str) or len(desc) > MAX_DESCRIPTION_CHARS:
            raise DeployError(f"secrets.{name}: description is a string of at most "
                              f"{MAX_DESCRIPTION_CHARS} characters")
        canon: dict = {"name": name, "required": required}
        if desc.strip():
            canon["description"] = desc.strip()
        sends_to = entry.get("sends_to")
        env = entry.get("env", False)
        if not isinstance(env, bool):
            raise DeployError(f"secrets.{name}: env must be true or false")
        if sends_to is not None and env:
            raise DeployError(f"secrets.{name}: sends_to and env are one or the other")
        if sends_to is not None:
            if not isinstance(sends_to, dict) or any(
                    k not in ("host", "header", "prefix") for k in sends_to):
                raise DeployError(f"secrets.{name}: sends_to is an object with host, header "
                                  "and an optional prefix")
            host = sends_to.get("host")
            host = host.strip().lower().rstrip(".") if isinstance(host, str) else ""
            if not host or host not in egress:
                raise DeployError(f"secrets.{name}: sends_to.host must be one of the app's "
                                  "egress hosts")
            header = sends_to.get("header")
            if not isinstance(header, str) or not SECRET_HEADER_RE.match(header):
                raise DeployError(f"secrets.{name}: sends_to.header is not a valid header name")
            if header.lower() in ("host", "content-length", "cookie", "set-cookie",
                                  "transfer-encoding", "connection"):
                raise DeployError(f"secrets.{name}: sends_to.header may not be {header}")
            prefix = sends_to.get("prefix", "")
            if not isinstance(prefix, str) or len(prefix) > SECRET_PREFIX_MAX_CHARS \
                    or any(ord(c) < 32 or ord(c) > 126 for c in prefix):
                raise DeployError(f"secrets.{name}: sends_to.prefix is printable text of at "
                                  f"most {SECRET_PREFIX_MAX_CHARS} characters")
            canon["sends_to"] = {"host": host, "header": header}
            if prefix:
                canon["sends_to"]["prefix"] = prefix
        elif env:
            canon["env"] = True
        out.append(canon)
    return out


def validate_inbound(block, handler_names: set[str], secret_names: set[str]) -> dict:
    """``{name: {verify, secret, handler, header?, prefix?, id_header?}}``:
    a public route per hook, verified by the
    platform with the named declared secret and the named scheme, waking
    ``handler`` with the event. A hook declares its handler (as
    ``on_trigger`` does): the name is unique across the handler kinds and
    is never a step. ``hmac_sha256`` needs the signature header (an optional
    ``prefix`` before the hex digest); ``hmac_sha256`` and ``bearer`` take an
    optional ``id_header`` (the vendor's event id, for de-duplication);
    ``stripe`` and ``github`` know their own headers."""
    if block is None:
        return {}
    if not isinstance(block, dict) or len(block) > MAX_INBOUND:
        raise DeployError(f"inbound must be an object of at most {MAX_INBOUND} hook names")
    out: dict = {}
    handlers_seen: set[str] = set()
    for name, spec in block.items():
        if not isinstance(name, str) or not HANDLER_NAME_RE.match(name):
            raise DeployError(f"inbound: {name!r} is not a valid hook name")
        if not isinstance(spec, dict) or any(
                k not in ("verify", "secret", "handler", "header", "prefix", "id_header") for k in spec):
            raise DeployError(f"inbound.{name}: an object with verify, secret, handler and, for "
                              "hmac_sha256, header (plus an optional prefix and id_header)")
        verify = spec.get("verify")
        if verify not in INBOUND_SCHEMES:
            raise DeployError(f"inbound.{name}: verify is one of {', '.join(INBOUND_SCHEMES)}")
        secret = spec.get("secret")
        if not isinstance(secret, str) or secret not in secret_names:
            raise DeployError(f"inbound.{name}: secret must name a declared secret")
        handler = spec.get("handler")
        if not isinstance(handler, str) or not HANDLER_NAME_RE.match(handler):
            raise DeployError(f"inbound.{name}: {handler!r} is not a valid handler name")
        if handler in handler_names:
            raise DeployError(f"inbound.{name}: {handler!r} is already a schedule, trigger or "
                              "event handler — an inbound hook declares a handler of its own")
        handlers_seen.add(handler)
        canon: dict = {"verify": verify, "secret": secret, "handler": handler}
        header = spec.get("header")
        prefix = spec.get("prefix")
        id_header = spec.get("id_header")
        if verify == "hmac_sha256":
            if not isinstance(header, str) or not SECRET_HEADER_RE.match(header):
                raise DeployError(f"inbound.{name}: hmac_sha256 needs the signature header's name")
            canon["header"] = header
            if prefix is not None:
                if not isinstance(prefix, str) or len(prefix) > SECRET_PREFIX_MAX_CHARS \
                        or any(ord(c) < 32 or ord(c) > 126 for c in prefix):
                    raise DeployError(f"inbound.{name}: prefix is printable text of at most "
                                      f"{SECRET_PREFIX_MAX_CHARS} characters")
                if prefix:
                    canon["prefix"] = prefix
        elif header is not None or prefix is not None:
            raise DeployError(f"inbound.{name}: header and prefix are for hmac_sha256 only")
        if id_header is not None:
            if verify not in ("hmac_sha256", "bearer"):
                raise DeployError(f"inbound.{name}: id_header is for hmac_sha256 and bearer "
                                  "(stripe and github carry their own event id)")
            if not isinstance(id_header, str) or not SECRET_HEADER_RE.match(id_header):
                raise DeployError(f"inbound.{name}: id_header is not a valid header name")
            canon["id_header"] = id_header
        out[name] = canon
    if len(handler_names | handlers_seen) > MAX_HANDLERS:
        raise DeployError(f"at most {MAX_HANDLERS} handlers, inbound hooks included")
    return out



@dataclass(frozen=True)
class CopyDeclaration:
    """What a release's own copy declares about its keys and its way out.
    ``dropped``: the entries the copy names that today's rules refuse, left
    out (for the log: names, never a value)."""
    secrets: tuple[dict, ...]
    egress: tuple[str, ...]
    inbound: dict
    dropped: tuple[str, ...] = ()


def _entries(block, kind: type, what: str, dropped: list[str]) -> list:
    """A block's entries, one each. A block of another shape than ``kind``
    (a list of hosts written as one string) holds no entry: it is left out
    whole, as ``what``, since no deploy took that shape."""
    if block is None:
        return []
    if isinstance(block, dict) and kind is dict:
        return list(block.items())
    if isinstance(block, list) and kind is list:
        return list(block)
    dropped.append(what)
    return []


def copy_declaration(tree_dir: Path) -> CopyDeclaration | None:
    """The secrets with their uses, the egress hosts and the inbound hooks a
    release's own ``app.json`` declares: the one reader of a copy's
    declaration (``releases.declared_secrets``, the live start, the egress
    and hook routes). Each entry is judged alone by the validators a deploy
    runs, and one they refuse is left out (``dropped``) while the rest stand:
    a copy an older version cut keeps what today's rules still take. The
    install's own name is dropped from the hosts and never refused. None only
    when the file cannot be read as an ``app.json``. Synchronous."""
    try:
        doc = read_app_json(tree_dir)
    except DeployError:
        return None
    dropped: list[str] = []
    hosts: list[str] = []
    for h in _entries(doc.get("egress"), list, "the hosts", dropped):
        try:
            [host] = _validate_public_hosts([h], "egress", 1)
        except (DeployError, ValueError):
            dropped.append(f"the host {h[:100]}" if isinstance(h, str) else "a host")
            continue
        if host not in hosts and len(hosts) < MAX_EGRESS_HOSTS:
            hosts.append(host)
    secrets: list[dict] = []
    for entry in _entries(doc.get("secrets"), list, "the secrets", dropped):
        try:
            [secret] = validate_secrets([entry], hosts)
        except (DeployError, ValueError):
            name = entry.get("name") if isinstance(entry, dict) else None
            dropped.append(f"the secret {name}" if isinstance(name, str) else "a secret")
            continue
        if any(s["name"] == secret["name"] for s in secrets) or len(secrets) >= MAX_SECRETS:
            dropped.append(f"the secret {secret['name']}")
            continue
        secrets.append(secret)
    names = {s["name"] for s in secrets}
    inbound: dict = {}
    for hook, spec in _entries(doc.get("inbound"), dict, "the hooks", dropped):
        try:
            if len(inbound) >= MAX_INBOUND:
                raise DeployError("not taken")
            inbound.update(validate_inbound({hook: spec}, set(), names))
        except DeployError:
            dropped.append(f"the hook {hook}")
    own = install_host()
    return CopyDeclaration(tuple(secrets), tuple(h for h in hosts if h != own), inbound, tuple(dropped))


def live_declaration(row: dict) -> CopyDeclaration | None:
    """:func:`copy_declaration` of the row's live release; None when none is
    live, or its copy is damaged or cannot be read. Synchronous."""
    try:
        live = releases.live_release_dir(row)
    except releases.ReleaseDamaged:
        return None
    return copy_declaration(live) if live is not None else None


def validate_requires(block) -> dict:
    """``{mcps: [name…], providers: [provider…]}`` — what the app needs to
    work; the card says which are met, nothing is granted by it."""
    if block is None:
        return {}
    if not isinstance(block, dict) or any(k not in ("mcps", "providers") for k in block):
        raise DeployError("requires must be an object with mcps and/or providers")
    out: dict = {}
    for k in ("mcps", "providers"):
        names = _str_list(block.get(k), f"requires.{k}", MAX_REQUIRES)
        if names:
            out[k] = names
    return out


def validate_app_json(doc: dict, agent: str, shared: bool,
                      source_dir: Path | None = None, *,
                      blueprint_tasks: frozenset[str] | None = None) -> Manifest:
    """The whole manifest, or ``DeployError``. ``source_dir`` is the folder
    the manifest describes: with it the steps' scripts are hashed into the
    block (every stored block comes from a call with it); a shape check
    before the folder exists passes None. ``blueprint_tasks``: a template's
    folder check, its buttons named by the blueprint's slugs."""
    unknown = sorted(k for k in doc if k not in ALLOWED_KEYS)
    if unknown:
        raise DeployError(f"app.json: unknown keys {unknown}")
    title = str(doc.get("title") or "").strip()
    if len(title) > 200:
        raise DeployError("app.json: title exceeds 200 characters")
    if doc.get("catalog"):
        raise DeployError("app.json: declare feeds and methods as actions "
                          "(type data_feed / platform), not under catalog")
    actions_json, err = _mf.validate_actions(doc.get("actions") or [], agent, shared,
                                             blueprint_tasks=blueprint_tasks)
    if actions_json is None:
        raise DeployError(f"app.json: {err}")
    # A folder app's server owns its data directory, where the per-viewer
    # documents would sit: it keeps per-viewer data in its own database.
    from services.apps.catalog import VIEWER_DATA_METHODS
    per_viewer = sorted({a.get("method") for a in json.loads(actions_json)
                         if a.get("type") == "platform" and a.get("method") in VIEWER_DATA_METHODS})
    if per_viewer:
        raise DeployError(f"app.json: {', '.join(per_viewer)} are for single-file apps; "
                          "a folder app keeps per-viewer data in its own database")
    files = app_folders.validate_files(doc.get("files"), shared)
    egress = validate_egress(doc.get("egress"))
    try:
        bindings = validate_bindings(doc.get("bindings"))
        exports = validate_exports(doc.get("exports"))
        handlers = validate_handlers(doc.get("handlers"), shared, {b["name"] for b in bindings})
        names = (set(handlers.get("on_schedule") or {}) | set(handlers.get("on_trigger") or [])
                 | set(handlers.get("on_event") or {}))
        steps = validate_steps(doc.get("steps"), names, source_dir)
        for name, events in (handlers.get("on_event") or {}).items():
            for e in events:
                m = STEP_EVENT_RE.match(e)
                if not m:
                    continue
                if m.group(1) not in steps:
                    raise DeployError(f"handlers.on_event.{name}: {e!r} names a step the app "
                                      "does not declare")
                if name in steps:
                    raise DeployError(f"handlers.on_event.{name}: a step does not wake on a step")
        requires = validate_requires(doc.get("requires"))
        secrets = validate_secrets(doc.get("secrets"), egress)
        inbound = validate_inbound(doc.get("inbound"), names, {s["name"] for s in secrets})
        external = validate_external(doc.get("external"))
    except DeployError as e:
        raise DeployError(f"app.json: {e}") from e
    ra = doc.get("deploy_requires_approval")
    if ra is not None and not isinstance(ra, bool):
        raise DeployError("app.json: deploy_requires_approval must be true or false")
    canon = task_store.canonical_actions_json
    return Manifest(
        title=title, actions_json=actions_json,
        files_json=canon(files) if (files["read"] or files["write"]) else "",
        egress_json=canon(egress) if egress else "",
        requires_approval=ra,
        handlers_json=canon(handlers) if handlers else "",
        exports_json=canon(exports) if exports else "",
        bindings_json=canon(bindings) if bindings else "",
        requires_json=canon(requires) if requires else "",
        steps_json=canon(steps) if steps else "",
        secrets_json=canon(secrets) if secrets else "",
        inbound_json=canon(inbound) if inbound else "",
        external_json=canon(external) if external else "",
        description=_description(doc.get("description")),
    )


# ── the folder on a satellite ───────────────────────────────────────────────


def working_manifest(row: dict, tree_dir: Path) -> Manifest | None:
    """The manifest a deploy of ``tree_dir`` (a copy of the row's working
    tree) would write: its app.json read without following a link and
    validated as the deploy validates it, the steps' scripts hashed; None
    when it would not deploy. Blocking (the step check spawns a parser)."""
    try:
        return validate_app_json(read_app_json(tree_dir), row["agent"], not row.get("username"),
                                 tree_dir)
    except DeployError:
        return None
