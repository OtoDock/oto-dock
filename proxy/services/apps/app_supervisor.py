"""One process per app server.

The registry lives in this process only: port, pid, launch token, activity,
open bridged sockets and backoff per ``(row id, instance)``, where the
instance is ``LIVE`` (the release the row serves), ``PREVIEW`` (the
working tree copied for the owner or an editor, with its own data) or
``CHECK`` (a copy a check or a render runs on scratch data). Every
server runs on a compute machine (``app_compute``). A new proxy process
starts with an empty table, and each machine's sign-in closes what another
process started.

Rules: wake on demand, only for an approved manifest; stdout and stderr in
one stream the supervisor owns, written to ``app.log`` in the release
directory (outside the app's mounts) and rotated here; health is any HTTP
answer below 500 to ``GET /_health`` within 20 s; idle stop after ten
minutes without a request or an open bridged socket; a crash restarts with
backoff (1 s doubling to 60 s) on the next request, the routes answering
503 meanwhile; a crash into backoff notifies the owner or every editor once
per episode; the idle sweep also stops any entry whose row is gone or
is a personal app whose owner lost the agent, and a live one whose row is
hidden or whose approval is no longer the one it started under.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.cookiejar
import logging
import os
import socket
import stat
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx

from auth import roles
from core import agent_folder, background
from services.apps import app_compute, app_sandbox, app_tokens, releases
from services.infra import safe_fs
from services.scripts.runner import ScrubForms, scrub, scrub_forms
from storage import database as task_store

if TYPE_CHECKING:
    from services.apps.app_json import CopyDeclaration

logger = logging.getLogger("otodock.apps")

HEALTH_TIMEOUT_S = 20.0
IDLE_STOP_S = 10 * 60
SWEEP_S = 30.0
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 60.0
HEALTHY_RESET_S = 10 * 60
DRAIN_S = 5.0
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_TAIL_LINES = 200
# The lines one instance writes to the app's log in a second; the rest are
# counted and named in one line, so a chatty server never floods the file.
# The in-memory tail keeps every line: a crash's last lines live there.
LOG_LINES_PER_S = 200
# The pipe reader's line limit (asyncio's default is 64 KB).
PIPE_LINE_LIMIT = 1024 * 1024
# Marks in the last log lines that classify an exit as the bucket being
# full rather than a bug.
QUOTA_MARKS = ("EDQUOT", "Disk quota exceeded", "SQLITE_FULL", "database or disk is full")

# The server state vocabulary, named once (the dashboard mirror is
# ``lib/status/appServer.ts``). ``Instance.state`` takes the first six;
# ``AppUnavailable.state`` adds the two holds. The state rides
# ``X-OtoDock-Server`` on a 503, the app shape's ``server``, the logs and
# deploy-status routes, and the runtime shim posts it into the iframe as
# ``server_status.state`` — with its own ``failed`` (``SHIM_FAILED``) for a
# server that stayed 503 past the shim's wait, never an ``Instance.state``.
STOPPED = "stopped"
STARTING = "starting"
UP = "up"
BACKOFF = "backoff"
QUOTA_FULL = "quota_full"
STATIC = "static"
UNAPPROVED = "unapproved"
SECRETS = "secrets"
STATES: frozenset[str] = frozenset({STOPPED, STARTING, UP, BACKOFF, QUOTA_FULL, STATIC, UNAPPROVED, SECRETS})
#: Routes to now: a healthy server, or a client-only app with no server.
SERVING: frozenset[str] = frozenset({UP, STATIC})
#: Held back with a ``last_error`` and a wait before the next start.
HELD: frozenset[str] = frozenset({BACKOFF, QUOTA_FULL})
SHIM_FAILED = "failed"

# The instance words, named once: ``Instance.name``, the second half of a
# registry key, and the ``instance`` a launch or viewer claim carries (the
# app proxy clamps an unknown word to ``LIVE``).
LIVE = "live"
PREVIEW = "preview"
CHECK = "check"
INSTANCES: tuple[str, ...] = (LIVE, PREVIEW, CHECK)


class AppUnavailable(Exception):
    """The server is not up and will not be for ``retry_after`` seconds."""

    def __init__(self, reason: str, retry_after: int = 5, state: str = BACKOFF) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.state = state


@dataclass
class Instance:
    row_id: str
    name: str                     # one of INSTANCES
    row: dict
    release_dir: Path
    data_dir: Path
    host_port: int = 0
    # Where the server answers: the compute machine's address on the network
    # only the proxy shares with it.
    address: str = "127.0.0.1"
    token: str = ""
    entry: str = ""
    proc: app_compute.RemoteProcess | None = None
    state: str = STOPPED          # STATES minus the two holds (AppUnavailable carries those)
    started_at: float = 0.0
    last_activity: float = field(default_factory=time.monotonic)
    healthy_since: float = 0.0
    ws_count: int = 0
    backoff_s: float = BACKOFF_MIN_S
    next_start_at: float = 0.0
    last_error: str = ""
    notified: bool = False
    # False for a picture drawn as a person (``app_render``, decision 56):
    # its output is read and dropped, no line in the app's log, no tail.
    log: bool = True
    stop_requested: bool = False
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    _pump: asyncio.Task | None = None
    _watch: asyncio.Task | None = None
    _tail: list[str] = field(default_factory=list)
    # Secrets: the values the child was handed (its `env`
    # secrets and the launch token), replaced by "[redacted]" in every
    # line the pump sees, so nothing the server prints keeps one.
    scrub: ScrubForms = field(default_factory=ScrubForms)
    # The secrets this instance's release declares in its own copy: the only
    # ones it is given, at its start and on its egress calls.
    secret_names: frozenset[str] = frozenset()
    # A live instance's own copy's declaration (``app_json.copy_declaration``):
    # how each secret is used, its hosts and its hooks, never the app's row.
    # None for a preview, a check, or a copy that cannot be read.
    declaration: CopyDeclaration | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.row_id, self.name)

    @property
    def base_url(self) -> str:
        return f"http://{self.address}:{self.host_port}"

    def ws_url(self, path: str) -> str:
        return f"ws://{self.address}:{self.host_port}/{path}"

    def touch(self) -> None:
        self.last_activity = time.monotonic()


_instances: dict[tuple[str, str], Instance] = {}
_locks: dict[tuple[str, str], asyncio.Lock] = {}


def _lock(key: tuple[str, str]) -> asyncio.Lock:
    return _locks.setdefault(key, asyncio.Lock())


def forget(row_id: str) -> None:
    """Drop what the registry keeps for an id that never comes back (a
    check's stub, whose instance is already stopped): its start locks and
    its derived signing key."""
    for name in INSTANCES:
        _locks.pop((row_id, name), None)
    app_tokens.forget(row_id)


def get(row_id: str, name: str = LIVE) -> Instance | None:
    return _instances.get((row_id, name))


def instances() -> list[Instance]:
    return list(_instances.values())


def _allow_hosts(row: dict, hosts: Sequence[str] | None = None) -> list[str]:
    """The egress hosts resolved to addresses: ``hosts`` (a live release's
    own copy's), else the row's approved ones; an unresolvable name is
    skipped (logged), never a wildcard. Public addresses only: a carve is a
    /32 that outranks the private-range blackholes, so a name its author
    points at a LAN or container address would open that address to the
    server."""
    from services.apps import manifest as _mf
    from services.infra.outbound_url import ip_blocked
    out: list[str] = []
    for host in (_mf.parse_egress(row) if hosts is None else hosts):
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError:
            logger.warning("App %s: egress host %s did not resolve", row.get("slug"), host)
            continue
        for info in infos:
            addr: str = info[4][0]  # type: ignore[assignment]  # typeshed types getaddrinfo()[4][0] as str | int; it is a str for AF_INET and AF_INET6
            if ip_blocked(addr):
                logger.warning("App %s: egress host %s resolved to %s, not a public address; "
                               "not opened", row.get("slug"), host, addr)
                continue
            if addr not in out:
                out.append(addr)
    return out


async def _write_log(inst: Instance, line: str) -> None:
    await append_log(inst.row, line)


#: The apps whose log could not be written, warned of once each.
_log_refused: set[str] = set()


def _clear_odd_name(root: Path, rel: str) -> None:
    """A link or a special file at a log's name removed (a link goes, its
    target stays): only the server writes there, and the log must go on."""
    try:
        st = safe_fs.lstat_beneath(root, rel)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode) and not stat.S_ISDIR(st.st_mode):
        safe_fs.unlink_beneath(root, rel, missing_ok=True)
        logger.warning("App log: removed a %s planted at %s", "link" if stat.S_ISLNK(st.st_mode) else "special file",
                       rel)


async def append_log(row: dict, line: str) -> None:
    """One line into the app's log (``app.log``, rotated at 5 MB): the
    server's pump and a step's trailer share it. Written
    beneath the agent's real folder with no link followed and never waiting
    on a pipe. A log that cannot be written loses the line, with one WARNING
    per app, and the pump goes on."""
    path = releases.log_path(row)

    def _sync() -> None:
        root, rel = agent_folder.beneath_agent(path, row["agent"])
        folder, _, name = rel.rpartition("/")
        rotated = f"{folder}/{name}.1"
        safe_fs.mkdirs_beneath(root, folder)
        for each in (rel, rotated):
            _clear_odd_name(root, each)
        try:
            if safe_fs.lstat_beneath(root, rel).st_size >= LOG_MAX_BYTES:
                safe_fs.rename_beneath(root, rel, rotated, replace=True)
        except OSError:
            pass
        fd = safe_fs.open_beneath(root, rel, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line)

    try:
        await asyncio.to_thread(_sync)
    except OSError:
        if row["id"] not in _log_refused:
            _log_refused.add(row["id"])
            logger.warning("App %s: its log could not be written", row.get("slug"), exc_info=True)


# What the network launcher prints on every start when the host has no
# IPv6 route, a loopback stub resolver and no syslog — four lines of pasta
# that mean nothing to an app's author and bury every real line of
# app_logs. Dropped from the log and the tail; a line that is not exactly
# one of these is kept.
_LAUNCHER_NOISE = (
    "Failed to send ", " bytes to syslog",
    "No external routable interface for IPv6",
    "Couldn't get any nameserver address",
)


def is_launcher_noise(line: str) -> bool:
    """True for pasta's start-up chatter (see ``_LAUNCHER_NOISE``)."""
    s = line.strip()
    if not s:
        return False
    if s.startswith("Failed to send ") and s.endswith(" bytes to syslog"):
        return True
    return s in _LAUNCHER_NOISE[2:]


async def _pump(inst: Instance) -> None:
    """Own the child's one pipe: every line goes to the log file and into
    the short in-memory tail the crash classifier and the tools read."""
    proc = inst.proc
    if proc is None or proc.stdout is None:
        return
    stamp = f"[{inst.name}]"
    second, kept, dropped = time.monotonic(), 0, 0

    async def _say_dropped() -> None:
        if dropped:
            await _write_log(inst, f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {stamp} [platform] "
                                   f"{dropped:,} lines dropped: the server wrote more than "
                                   f"{LOG_LINES_PER_S} lines a second.\n")
    try:
        while True:
            try:
                raw = await proc.stdout.readline()
            except ValueError:
                # A line past the reader's limit (asyncio drops what it
                # held): keep reading, or the pipe fills and the child
                # blocks on its next write for good.
                raw = f"[a line longer than {PIPE_LINE_LIMIT} bytes was not kept]\n".encode()
            if not raw:
                await _say_dropped()
                return
            if not inst.log:
                continue
            text = raw.decode("utf-8", "replace")
            if is_launcher_noise(text):
                continue
            if inst.scrub:
                text = scrub(text, inst.scrub)
            inst._tail.append(text.rstrip("\n"))
            del inst._tail[:-LOG_TAIL_LINES]
            now = time.monotonic()
            if now - second >= 1.0:
                await _say_dropped()
                second, kept, dropped = now, 0, 0
            if kept >= LOG_LINES_PER_S:
                dropped += 1
                continue
            kept += 1
            await _write_log(inst, f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {stamp} {text}")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("App %s: log pump failed", inst.row.get("slug"))


async def _watch(inst: Instance) -> None:
    """Wait for the child; a death nobody asked for goes to backoff."""
    proc = inst.proc
    if proc is None:
        return
    code = await proc.wait()
    if inst._pump is not None:
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
            await asyncio.wait_for(inst._pump, timeout=2)
    if inst.stop_requested or _instances.get(inst.key) is not inst:
        inst.state = STOPPED
        inst.closed.set()
        return
    tail = "\n".join(inst._tail[-5:])
    inst.last_error = f"exited with code {code}"
    if any(mark in tail for mark in QUOTA_MARKS):
        inst.state = QUOTA_FULL
        inst.last_error = "the storage quota is full"
    else:
        inst.state = BACKOFF
    inst.next_start_at = time.monotonic() + inst.backoff_s
    inst.backoff_s = min(inst.backoff_s * 2, BACKOFF_MAX_S)
    inst.closed.set()
    logger.warning("App %s (%s) %s; next start in %.0fs", inst.row.get("slug"),
                   inst.name, inst.last_error, inst.next_start_at - time.monotonic())
    if not inst.notified and inst.name == LIVE:
        inst.notified = True
        try:
            await _notify_crash(inst)
        except Exception:
            logger.exception("App %s: crash notification failed", inst.row.get("slug"))


async def _notify_crash(inst: Instance) -> None:
    """Tell the owner (personal app) or every editor and manager (shared
    app) once per backoff episode."""
    from services.notifications.notification_manager import fire_notification
    from storage.identity import db_users
    row = inst.row
    if row.get("username"):
        targets = [row.get("owner_sub") or ""]
    else:
        targets = [u["sub"] for u in db_users.get_agent_users(row["agent"])
                   if roles.can_edit(u.get("agent_role"))]
    title = f"{row.get('title') or row.get('slug')} stopped"
    body = (f"The app's server {inst.last_error}. It restarts when someone opens it, "
            "and Logs in the app's menu shows why.")
    for sub in [t for t in targets if t]:
        await fire_notification(
            title, body, severity="warning", scope="user", target=sub,
            source="app", source_id=row["id"], agent_slug=row["agent"],
            href=f"/apps/{row['id']}",
        )


async def _health(inst: Instance) -> bool:
    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
        while time.monotonic() < deadline:
            proc = inst.proc
            if proc is None or proc.returncode is not None:
                return False
            try:
                r = await client.get(f"{inst.base_url}/_health")
            except (httpx.HTTPError, OSError, AttributeError):
                # A server not listening yet: anyio raises AttributeError
                # (``getpeername`` on a socket the refused connect closed)
                # beside httpx's own connect errors; it retries in the window.
                r = None
            if r is not None and r.status_code < 500:
                return True
            await asyncio.sleep(0.25)
    return False


async def _launch(inst: Instance, *, preview: bool, allow_hosts: list[str] | None = None,
                  secrets: dict[str, str] | None = None) -> None:
    """Start the server on the compute machine that serves the platform's
    place and pump its output. With none the start is refused: the platform
    starts no app server itself. ``allow_hosts`` overrides the row's
    approved egress (the render of an unapproved manifest runs with none);
    ``secrets`` are the app's ``env`` secrets, merged for the live instance
    only: a preview or a check runs code nobody approved and never receives
    a value."""
    row = inst.row
    # A live release reaches the hosts its own copy declares, and none when
    # that copy cannot be read: never the row's, which may be another
    # release's manifest.
    own = (tuple(inst.declaration.egress) if inst.declaration else ()) if inst.name == LIVE else None
    allow = allow_hosts if allow_hosts is not None else await asyncio.to_thread(_allow_hosts, row, own)
    if inst.name != LIVE:
        secrets = None
    machine = app_compute.place()
    if machine is None:
        raise app_sandbox.AppStartError(app_compute.NOT_CONNECTED)
    proc = app_compute.RemoteProcess(machine["id"], inst)
    # Before the frame: early output is kept, and a start the caller gives
    # up on has a handle to stop.
    inst.proc = proc
    inst._tail = []
    inst._pump = asyncio.create_task(_pump(inst))
    await app_compute.launch(inst, proc, preview=preview, allow_hosts=allow, secrets_env=secrets)


async def _kill(proc: app_compute.RemoteProcess) -> None:
    await proc.end(DRAIN_S)


def _say_fewer_names(row: dict, release_dir: Path, declaration) -> None:
    """The log's line when a live start gives its release fewer secrets than
    the app's row declares: the names, never a value. A copy whose
    ``app.json`` cannot be read gets no secret and no host, and its status
    says the release is damaged (``app_deploy.status``)."""
    from services.apps import app_secrets
    row_names = {s["name"] for s in app_secrets.declared(row)}
    given = {s["name"] for s in declaration.secrets} if declaration else set()
    left = sorted(row_names - given)
    if declaration is None:
        logger.warning("App %s: release %s: its app.json cannot be read, so it starts with no secret "
                       "and reaches no host",
                       row.get("slug"), release_dir.name)
        return
    if declaration.dropped:
        logger.warning("App %s: release %s: today's rules refuse %s in its app.json, so it starts without them",
                       row.get("slug"), release_dir.name, ", ".join(declaration.dropped))
    if left:
        logger.warning("App %s: release %s declares fewer secrets than the app, so it starts without %s",
                       row.get("slug"), release_dir.name, ", ".join(left))


async def start(row: dict, name: str = LIVE, *, release_dir: Path | None = None,
                data_dir: Path | None = None, allow_hosts: list[str] | None = None,
                log: bool = True) -> Instance:
    """Start (or return the running) instance of ``row``. Raises
    ``AppStartError`` when it cannot come up; the previous instance of the
    same key, if any, is replaced only after the new one is healthy when
    the caller passes a new release directory (blue/green: see
    ``app_deploy``), else stopped first. ``allow_hosts`` overrides the
    approved egress for a ``check`` instance (none while unapproved)."""
    key = (row["id"], name)
    async with _lock(key):
        existing = _instances.get(key)
        if existing and existing.state in SERVING and release_dir is None:
            existing.touch()
            return existing
        if name != CHECK and not task_store.app_actions_approved(row):
            raise AppUnavailable("the app is waiting for approval", 30, state=UNAPPROVED)
        # A dormant app (a personal app whose owner lost the agent, an app
        # paused with its agent) never starts, whichever route asked.
        if name != CHECK and await asyncio.to_thread(task_store.app_row_dormant, row):
            raise app_sandbox.AppStartError(await asyncio.to_thread(task_store.dormant_reason, row)
                                            or "the owner no longer has access to this agent")
        # Secrets: a required secret without a value keeps the
        # live server down the way a waiting approval does; a preview or a
        # check runs without any value and so waits for none. A live release
        # runs by its own copy's declaration, read once here: which secrets
        # it needs, how each is used, its hosts and its hooks. The row may
        # carry a waiting release's manifest (an approved one stays there).
        secrets: dict[str, str] = {}
        declaration = None
        if name == LIVE:
            from services.apps import app_secrets
            from services.apps.app_json import copy_declaration
            copy = release_dir if release_dir is not None else await asyncio.to_thread(
                releases.live_release_dir, row)
            declaration = await asyncio.to_thread(copy_declaration, copy) if copy is not None else None
            declared = declaration.secrets if declaration else ()
            missing = await asyncio.to_thread(app_secrets.missing_required, row, declared)
            if missing:
                raise AppUnavailable("waiting for a secret to be set: " + ", ".join(missing),
                                     30, state=SECRETS)
            secrets = await asyncio.to_thread(app_secrets.env_values, row, declared)
        # Before the launch's try, where a raise would be booked as a crash.
        if name == LIVE and release_dir is None and app_compute.awaited():
            raise AppUnavailable("the app is starting again", 2, state=STARTING)
        if name == LIVE and release_dir is None and app_compute.place() is None:
            # No compute machine: nothing starts the server now, and the
            # page asks again when one is back.
            raise AppUnavailable(app_compute.NOT_CONNECTED, 30, state=STARTING)
        if existing and existing.state == BACKOFF and release_dir is None \
                and time.monotonic() < existing.next_start_at:
            raise AppUnavailable(existing.last_error or "starting soon",
                                 int(existing.next_start_at - time.monotonic()) + 1)
        if release_dir is None:
            if name == PREVIEW:
                release_dir = releases.preview_dir(row)
            else:
                release_dir = releases.live_release_dir(row)
            if release_dir is None:
                raise app_sandbox.AppStartError("the app has no release to run")
        # A preview of code that waits for a person for its server (a new
        # one, or a changed one of an app that holds secrets) reaches no
        # outside host before then (``releases.held_for_a_person``), at this
        # start and at every restart.
        if name == PREVIEW and allow_hosts is None and await asyncio.to_thread(
                releases.held_for_a_person, row, release_dir):
            allow_hosts = []
        if data_dir is None:
            data_dir = (release_dir / "data") if name == PREVIEW else releases.app_data_dir(row)
        entry = app_sandbox.server_entry(release_dir)
        inst = Instance(row_id=row["id"], name=name, row=row, release_dir=release_dir,
                        data_dir=data_dir, entry=entry, log=log)
        if name == LIVE:
            inst.declaration = declaration
            inst.secret_names = frozenset(s["name"] for s in declaration.secrets) if declaration else frozenset()
            _say_fewer_names(row, release_dir, declaration)
        if existing is not None:
            inst.backoff_s = existing.backoff_s
            inst.notified = existing.notified
        if not entry:
            inst.state = STATIC
            if existing is not None and existing.proc is not None:
                await stop(row["id"], name)
            _instances[key] = inst
            return inst
        try:
            await asyncio.to_thread(_make_folder, data_dir)
        except OSError as exc:
            raise app_sandbox.AppStartError("the app's data folder could not be made") from exc
        # The data mount point must exist under the read-only /app (a
        # release carries one; a working tree run by the smoke may not).
        with contextlib.suppress(OSError):
            await asyncio.to_thread(_make_folder, release_dir / "data")
        inst.token = app_tokens.mint(row["id"], app_tokens.PURPOSE_LAUNCH,
                                     {"sub": f"app:{row['id']}", "instance": name},
                                     app_tokens.LAUNCH_TTL_S)
        inst.state = STARTING
        inst.started_at = time.monotonic()
        inst.scrub = scrub_forms([inst.token, *secrets.values()])
        try:
            await _launch(inst, preview=(name == PREVIEW), allow_hosts=allow_hosts,
                          secrets=secrets or None)
            if not await _health(inst):
                tail = "\n".join(inst._tail[-5:])
                raise app_sandbox.AppStartError(
                    f"the server did not answer /_health within {int(HEALTH_TIMEOUT_S)}s"
                    + (f": {tail}" if tail else ""))
        except asyncio.CancelledError:
            # The caller gave up (a check's budget, a request that went
            # away): nothing may keep running unregistered, holding a port.
            if inst.proc is not None:
                background.spawn(inst.proc.end(DRAIN_S), name="app-server-stop", owner="apps", at_stop=background.FINISH)
            if inst._pump is not None:
                inst._pump.cancel()
            inst.state = STOPPED
            raise
        except Exception as e:
            if inst.proc is not None:
                await _kill(inst.proc)
            if inst._pump is not None:
                inst._pump.cancel()
            inst.state = BACKOFF
            inst.last_error = str(e)
            inst.next_start_at = time.monotonic() + inst.backoff_s
            inst.backoff_s = min(inst.backoff_s * 2, BACKOFF_MAX_S)
            if existing is None or existing.state != UP:
                _instances[key] = inst
            logger.warning("App %s (%s) failed to start: %s", row.get("slug"), name, e)
            raise app_sandbox.AppStartError(str(e)) from e
        inst.state = UP
        inst.healthy_since = time.monotonic()
        inst.backoff_s = BACKOFF_MIN_S
        inst.touch()
        inst._watch = background.spawn(_watch(inst), name="watch", owner="app-watch", at_stop=background.CANCEL)
        old = _instances.get(key)
        _instances[key] = inst
        if old is not None and old is not inst and old.proc is not None:
            await _drain_and_stop(old)
        logger.info("App %s (%s) up on %s:%d (pid %s, release %s)", row.get("slug"),
                    name, inst.address, inst.host_port, inst.proc.pid if inst.proc else "-",
                    inst.release_dir.name)
        return inst


async def _drain_and_stop(old: Instance) -> None:
    """Give an instance that a newer one replaced a moment to finish what
    is in flight, then stop it (its bridged sockets close with 1012 and
    the runtime reconnects to the new instance)."""
    old.stop_requested = True
    await asyncio.sleep(min(DRAIN_S, 1.0))
    if old.proc is not None:
        await _kill(old.proc)
    old.state = STOPPED
    old.closed.set()


async def stop(row_id: str, name: str | None = None) -> int:
    """Stop the live instance, the preview, or both (``name=None``).
    Returns how many processes were stopped."""
    names = (name,) if name else INSTANCES
    count = 0
    for n in names:
        inst = _instances.pop((row_id, n), None)
        if inst is None:
            continue
        inst.stop_requested = True
        if inst.proc is not None and inst.proc.returncode is None:
            await _kill(inst.proc)
            count += 1
        if inst._pump is not None:
            inst._pump.cancel()
        inst.state = STOPPED
        inst.closed.set()
    return count


async def ensure_up(row: dict, name: str = LIVE) -> Instance:
    """The instance to route to, started if needed. Raises
    ``AppUnavailable`` (503 with Retry-After for the routes) when the
    server is in backoff, unapproved, or fails to start now."""
    inst = _instances.get((row["id"], name))
    if inst is not None and inst.state in SERVING:
        inst.touch()
        return inst
    if inst is not None and inst.state in HELD:
        wait = inst.next_start_at - time.monotonic()
        if wait > 0 or inst.state == QUOTA_FULL:
            raise AppUnavailable(inst.last_error or "starting soon",
                                 max(1, int(wait) + 1), state=inst.state)
    try:
        return await start(row, name)
    except app_sandbox.AppStartError as e:
        fresh = _instances.get((row["id"], name))
        wait = (fresh.next_start_at - time.monotonic()) if fresh else BACKOFF_MIN_S
        raise AppUnavailable(str(e), max(1, int(wait) + 1)) from e


def unreachable(inst: Instance) -> None:
    """A dial of ``inst`` failed (the proxied routes, the socket bridge)."""
    app_compute.unreachable(inst)


def touch(row_id: str, name: str = LIVE) -> None:
    inst = _instances.get((row_id, name))
    if inst is not None:
        inst.touch()


def ws_opened(row_id: str, name: str = LIVE) -> None:
    inst = _instances.get((row_id, name))
    if inst is not None:
        inst.ws_count += 1
        inst.touch()


def ws_closed(row_id: str, name: str = LIVE) -> None:
    inst = _instances.get((row_id, name))
    if inst is not None:
        inst.ws_count = max(0, inst.ws_count - 1)
        inst.touch()


def status(row_id: str) -> dict:
    """What the tools and the dashboard show about the server."""
    inst = _instances.get((row_id, LIVE))
    preview = _instances.get((row_id, PREVIEW))
    out = {"server": inst.state if inst else STOPPED,
           "error": (inst.last_error if inst and inst.state in HELD else ""),
           "retry_after": (max(0, int(inst.next_start_at - time.monotonic()))
                           if inst and inst.state == BACKOFF else 0),
           "preview": preview.state if preview else STOPPED}
    return out


def _log_window(root: Path, rel: str) -> list[str]:
    """The lines of one half of the log, read beneath the agent's real
    folder with no link followed: at most its last ``2 * LOG_MAX_BYTES``
    (an honest half is under 5 MB and a line, so it is read whole), a first
    line the window cut dropped."""
    fd, st = safe_fs.open_regular_for_read(root, rel)
    try:
        start = max(0, st.st_size - 2 * LOG_MAX_BYTES)
        data = b"".join(safe_fs.iter_fd(fd, start, st.st_size - start))
    finally:
        os.close(fd)
    text = data.decode("utf-8", "replace")
    if start:
        text = text.partition("\n")[2]
    return text.splitlines()


def _make_folder(path: Path) -> None:
    """``path`` and its missing parents made beneath the agent's real folder
    with no link followed; a folder in no agent's folder is refused."""
    safe_fs.mkdirs_beneath(*agent_folder.beneath_agent(path))


def read_log_tail(row: dict, lines: int = LOG_TAIL_LINES) -> str:
    """The last ``lines`` of the app's log (both rotation halves)."""
    path = releases.log_path(row)
    out: list[str] = []
    try:
        root, rel = agent_folder.beneath_agent(path, row["agent"])
    except OSError:
        return ""
    for each in (f"{rel}.1", rel):
        try:
            out.extend(_log_window(root, each))
        except OSError:
            continue
    return "\n".join(out[-max(1, min(lines, 2000)):])


async def smoke(row: dict, tree_dir: Path) -> dict:
    """``check_app``'s smoke: start the working tree's server on a scratch
    port with a scratch data directory, wait for health, stop. Never touches
    the live database. It waits for the app's deploy lock, as a render
    does: a start under the same key replaces the check instance a render
    (a picture as a person among them) draws on."""
    entry = app_sandbox.server_entry(tree_dir)
    if not entry:
        return {"ok": True, "server": "none"}
    scratch = await asyncio.to_thread(releases.scratch_data_dir, row)
    try:
        key = (row["id"], CHECK)
        # The declared hosts open only once a person approved the manifest
        # (the rendered check's rule); a smoke of an unapproved manifest
        # runs with none.
        allow: list[str] | None = None if task_store.app_actions_approved(row) else []
        async with releases._deploy_lock(row["id"]):
            try:
                inst = await start(row, CHECK, release_dir=tree_dir, data_dir=scratch,
                                   allow_hosts=allow)
            except (app_sandbox.AppStartError, AppUnavailable) as e:
                failed = _instances.pop(key, None)
                tail = "\n".join(failed._tail[-20:]) if failed else ""
                return {"ok": False, "server": "failed", "reason": str(e), "log": tail}
            tail = "\n".join(inst._tail[-20:])
            await stop(row["id"], CHECK)
        return {"ok": True, "server": "up", "log": tail}
    finally:
        await asyncio.to_thread(releases.remove_tree, scratch)


async def sweep_once() -> None:
    # Due handler deliveries wake their apps first; a
    # draining app is never idle-stopped under its drain.
    from services.apps import app_handlers
    try:
        await app_handlers.sweep()
    except Exception:
        logger.exception("App handler drain failed (continuing)")
    now = time.monotonic()
    for inst in list(_instances.values()):
        row, dormant = await asyncio.to_thread(_row_and_dormancy, inst.row_id)
        # A dormant personal app's server stops here too: the offboarding
        # event is sent once, and a request in flight at the removal could
        # have started it again just after. So does a live server whose
        # approval left the row after a request read the row it started.
        if row is None or dormant or (inst.name == LIVE and (row.get("hidden") or _approval_left(inst, row))):
            await stop(inst.row_id)
            continue
        if inst.state == UP and inst.ws_count == 0 and now - inst.last_activity > IDLE_STOP_S \
                and not app_handlers.draining(inst.row_id):
            logger.info("App %s (%s) idle for %ds, stopping", inst.row.get("slug"),
                        inst.name, int(now - inst.last_activity))
            await stop(inst.row_id, inst.name)
            continue
        if inst.state == UP and inst.notified and now - inst.healthy_since > HEALTHY_RESET_S:
            inst.notified = False
        if inst.state == STOPPED and inst.name == CHECK:
            _instances.pop(inst.key, None)


def _approval_left(inst: Instance, row: dict) -> bool:
    """Whether the approval a live instance started under is no longer the
    row's: voided, or another manifest's since. A release that waits
    with a changed manifest leaves the approval in place, and the live
    server with it."""
    return (row.get("actions_approved_sig") or "") != (inst.row.get("actions_approved_sig") or "")


def _row_and_dormancy(row_id: str) -> tuple[dict | None, bool]:
    row = task_store.get_app(row_id)
    return row, bool(row) and task_store.app_row_dormant(cast("dict", row))


async def sweep_loop() -> None:
    while True:
        try:
            await asyncio.sleep(SWEEP_S)
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("App supervisor sweep failed (continuing)")


async def stop_all() -> None:
    # A drain cancelled here leaves its row in flight for the boot reset.
    from services.apps import app_handlers
    await app_handlers.cancel_drains()
    for key in list(_instances):
        await stop(key[0], key[1])


UPSTREAM_TIMEOUT_S = 30.0
# A compute machine that went away answers nothing rather than refusing: a
# dial must not spend a request's whole timeout finding that out.
REMOTE_CONNECT_S = 3.0


_client: httpx.AsyncClient | None = None


class _NoCookieJar(http.cookiejar.CookieJar):
    """A jar that keeps nothing: every app server of a compute machine
    answers on that machine's one address, so a jar would replay one app's
    ``Set-Cookie`` to every other app."""

    def extract_cookies(self, response, request) -> None:
        return None

    def add_cookie_header(self, request) -> None:
        return None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_S, follow_redirects=False, trust_env=False)
        _client.cookies.jar = _NoCookieJar()
    return _client


async def forward(inst: Instance, method: str, path: str,
                  headers: list[tuple[str, str]], body: bytes, *,
                  timeout: float = UPSTREAM_TIMEOUT_S) -> httpx.Response:
    """One request to a running instance over the shared client (no cookie
    jar, no redirects), streamed — the caller reads and closes it. Shared by
    the proxied routes, the handler fire (``services/apps/app_handlers.py``)
    and the bindings broker."""
    client = _http()
    bound = httpx.Timeout(timeout, connect=REMOTE_CONNECT_S)
    req = client.build_request(method, f"{inst.base_url}{path}", headers=headers,
                               content=body, timeout=bound)
    try:
        return await client.send(req, stream=True)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        app_compute.unreachable(inst)
        raise
