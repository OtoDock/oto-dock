"""Drive the real `otodock-db-init` one-shot against a throwaway Postgres.

The script is taken from `docker-compose.yml` (the `otodock-db-init` command)
and run exactly as compose runs it: in a container of the pinned Postgres
image, the socket volume mounted read-only at /var/run/postgresql, on a
private internal bridge where the server answers as `otodock-postgres`. This
proves the role design end to end: the app role `otodock` is a
NOSUPERUSER owner that follows POSTGRES_PASSWORD, the superuser `otodock_admin`
keeps no network password unless OTODOCK_DB_ADMIN_PASSWORD opts in, and every
heal path works over the socket alone.

Skipped without a usable docker daemon or the pinned image (never pulled here).
Each test owns one Postgres and chains its cases: under xdist the functions of
a module land on different workers, so a case cannot depend on a sibling.

A stack's names carry the suite's run (``OTO_TEST_RUN_ID``: the run's start
and its controller's process) and the worker. A stack removes itself when the
test ends, when the process is told to stop (TERM, HUP) and, for a run killed
outright, at the next run's start, which removes the stacks of runs that are
gone and keeps those of runs still going.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime

import pytest
import yaml

from tests._paths import REPO_ROOT

pytestmark = [pytest.mark.slow, pytest.mark.timeout(300)]

_COMPOSE = REPO_ROOT / "docker-compose.yml"
_SOCK = "/var/run/postgresql"
_APP_PW = "app-pw-" + uuid.uuid4().hex[:12]
_SUPER_Q = "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
_PREFIX = "b2t-"
_RUN = os.environ["OTO_TEST_RUN_ID"]
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "main")
# A name made before the names carried their run: removed only once older than
# any run of this module can be (its tests stop at 300 s).
_UNNAMED_RUN_AGE_S = 3600
# The removals inside a signal handler: short, the process is on its way out.
_SIGNAL_RM_TIMEOUT_S = 10
# A start's sweep of earlier runs: a slow daemon leaves them to the next start.
_SWEEP_TIMEOUT_S = 30


def _docker(*args: str, input: str | None = None, check: bool = True, timeout: int = 90):
    return subprocess.run(
        ["docker", *args], input=input, text=True, capture_output=True,
        check=check, timeout=timeout,
    )


def _image() -> str:
    m = re.search(r"\$\{POSTGRES_IMAGE:-([^}]+)\}", _COMPOSE.read_text())
    assert m, "docker-compose.yml pins POSTGRES_IMAGE"
    return m.group(1)


def _script() -> str:
    compose = yaml.safe_load(_COMPOSE.read_text())
    cmd = compose["services"]["otodock-db-init"]["command"]
    assert cmd[:2] == ["sh", "-c"]
    raw = cmd[2]
    assert "$" not in raw.replace("$$", "")
    return raw.replace("$$", "$")


@pytest.fixture(scope="module")
def image() -> str:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    try:
        _docker("info", timeout=15)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pytest.skip("the docker daemon is not reachable")
    img = _image()
    if _docker("image", "inspect", img, check=False).returncode != 0:
        pytest.skip(f"{img} is not present locally (docker pull {img})")
    _reap_leftovers()
    return img


def _process_started(pid: int) -> float | None:
    """When a process started, in seconds of the epoch; None when unknown."""
    try:
        ticks = int(open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in open("/proc/stat") if line.startswith("btime "))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def _run_alive(run: str) -> bool:
    """Whether the run named by an ``OTO_TEST_RUN_ID`` still goes: its controller
    lives, and is the process that started the run, not a later one that took its
    number."""
    try:
        started, pid = int(run[:8], 16), int(run[8:], 16)
    except ValueError:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    born = _process_started(pid)
    return born is None or born <= started + 2


# Docker's times: "2026-11-20T04:21:56.748547471Z" (a container),
# "2026-11-06 19:34:22.862055893 +0000 UTC" (a network), "2026-11-14T11:22:08Z" (a volume).
_DOCKER_TIME = re.compile(r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)")


def _epoch(raw: str) -> float | None:
    m = _DOCKER_TIME.match(raw.strip())
    if not m:
        return None
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)[:3] + ":" + m.group(3)[-2:]
    return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{zone}").timestamp()


def _created(kind: str, name: str) -> float | None:
    field = "{{.CreatedAt}}" if kind == "volume" else "{{.Created}}"
    inspect = ["inspect"] if kind == "container" else [kind, "inspect"]
    try:
        return _epoch(_docker(*inspect, "-f", field, name, check=False, timeout=_SWEEP_TIMEOUT_S).stdout)
    except subprocess.TimeoutExpired:
        return None


def _gone(kind: str, name: str) -> bool:
    """Whether a stack's object belongs to no run that still goes."""
    parts = name.split("-")
    if len(parts) == 5:                     # b2t-<run>-<worker>-<id>-<what>
        return not _run_alive(parts[1])
    if len(parts) == 3:                     # b2t-<id>-<what>, before names carried their run
        made = _created(kind, name)
        return made is not None and time.time() - made > _UNNAMED_RUN_AGE_S
    return False


def _reap_leftovers() -> list[str]:
    """Remove what killed runs left: containers first, then what they held. What
    docker does not answer in time is left to the next start."""
    listings = (("container", ["ps", "-a", "--format", "{{.Names}}"], ["rm", "-f", "-v"]),
                ("network", ["network", "ls", "--format", "{{.Name}}"], ["network", "rm"]),
                ("volume", ["volume", "ls", "--format", "{{.Name}}"], ["volume", "rm"]))
    removed = []
    for kind, listing, remove in listings:
        try:
            names = _docker(*listing, "--filter", f"name={_PREFIX}", check=False, timeout=_SWEEP_TIMEOUT_S).stdout.split()
        except subprocess.TimeoutExpired:
            continue
        for name in names:
            if name.startswith(_PREFIX) and _gone(kind, name):
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _docker(*remove, name, check=False, timeout=_SWEEP_TIMEOUT_S)
                    removed.append(name)
    return removed


# The stacks of this process still open, and the handlers they replaced: the
# handlers go in with the first stack and come back with the last, so stacks
# closed in any order leave them as they were.
_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
_OPEN: list[_Stack] = []
_PREVIOUS: dict[int, object] = {}


def _on_signal(signum, frame) -> None:
    """Remove every open stack, then let the signal do what it did before."""
    previous = _PREVIOUS.get(signum)
    try:
        for stack in list(_OPEN):
            stack.close(timeout=_SIGNAL_RM_TIMEOUT_S)
    finally:
        if callable(previous):
            previous(signum, frame)
        else:
            os.kill(os.getpid(), signum)


def _watch(stack: _Stack) -> None:
    """Remove the stacks on TERM and HUP too, which end the process with no
    finally: a run timed out from outside, a terminal closed. A signal the
    process ignores (a run under nohup) ends nothing, so it is left alone and
    the stacks stay for their tests."""
    if not _PREVIOUS and threading.current_thread() is threading.main_thread():
        for signum in _SIGNALS:
            if signal.getsignal(signum) is not signal.SIG_IGN:
                _PREVIOUS[signum] = signal.signal(signum, _on_signal)
    _OPEN.append(stack)


def _unwatch(stack: _Stack) -> None:
    if stack in _OPEN:
        _OPEN.remove(stack)
    if not _OPEN:
        for signum, previous in _PREVIOUS.items():
            signal.signal(signum, previous if previous is not None else signal.SIG_DFL)
        _PREVIOUS.clear()


class _Stack:
    """One throwaway Postgres on its own internal bridge with a shared socket volume."""

    def __init__(self, image: str, *, bootstrap_user: str, script: str):
        uid = uuid.uuid4().hex[:8]
        self.image = image
        self.script = script
        name = f"{_PREFIX}{_RUN}-{_WORKER}-{uid}"
        self.net = f"{name}-net"
        self.sock = f"{name}-sock"
        self.pg = f"{name}-pg"
        self._up: list[str] = []
        _watch(self)
        try:
            _docker("network", "create", "--internal", self.net)
            self._up.append("net")
            _docker("volume", "create", self.sock)
            self._up.append("sock")
            _docker(
                "run", "-d", "--name", self.pg, "--network", self.net,
                "--network-alias", "otodock-postgres",
                "-v", f"{self.sock}:{_SOCK}",
                "-e", f"POSTGRES_USER={bootstrap_user}",
                "-e", f"POSTGRES_PASSWORD={_APP_PW}",
                "-e", "POSTGRES_DB=otodock",
                image,
            )
            self._up.append("pg")
            self.wait_tcp()
        except Exception:
            self.close()
            raise

    def wait_tcp(self, timeout: float = 60) -> None:
        # The entrypoint's initdb server is socket-only, so the socket answers
        # before the real server does: wait for TCP inside the container.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = _docker("inspect", "-f", "{{.State.Running}}", self.pg, check=False).stdout.strip()
            assert state == "true", _docker("logs", self.pg, check=False).stdout[-2000:]
            r = _docker("exec", self.pg, "pg_isready", "-q", "-h", "127.0.0.1", "-p", "5432", check=False)
            if r.returncode == 0:
                return
            time.sleep(0.5)
        raise AssertionError("postgres never accepted TCP")

    def sql(self, sql: str, *, user: str = "otodock_admin") -> str:
        r = _docker("exec", "-i", self.pg, "psql", "-X", "-tAq", "-v", "ON_ERROR_STOP=1",
                    "-U", user, "-d", "otodock", input=sql)
        return r.stdout.strip()

    def tcp_login(self, user: str, password: str) -> subprocess.CompletedProcess:
        return _docker(
            "run", "--rm", "--network", self.net, "-e", f"PGPASSWORD={password}", self.image,
            "psql", "-X", "-tAq", "-h", "otodock-postgres", "-U", user, "-d", "otodock",
            "-c", _SUPER_Q, check=False,
        )

    def run_init(self, *, admin_pw: str = "", app_pw: str = _APP_PW) -> subprocess.CompletedProcess:
        return _docker(
            "run", "--rm", "--network", self.net,
            "-v", f"{self.sock}:{_SOCK}:ro",
            "-e", "POSTGRES_DB=otodock",
            "-e", f"OTODOCK_DB_APP_PASSWORD={app_pw}",
            "-e", f"OTODOCK_DB_ADMIN_PASSWORD={admin_pw}",
            "-e", "OTODOCK_DB_INIT_WAIT_S=90",
            self.image, "sh", "-c", self.script, check=False, timeout=150,
        )

    def kill_and_start(self) -> None:
        _docker("kill", self.pg)
        _docker("start", self.pg)
        self.wait_tcp()

    def close(self, timeout: int = 90) -> None:
        """Remove what the stack made. A removal docker does not finish in time is
        left to the next run's start."""
        for part, remove in (("pg", ("rm", "-f", "-v", self.pg)), ("net", ("network", "rm", self.net)),
                             ("sock", ("volume", "rm", self.sock))):
            if part in self._up:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _docker(*remove, check=False, timeout=timeout)
        self._up.clear()
        _unwatch(self)


def _ok(r: subprocess.CompletedProcess) -> str:
    assert r.returncode == 0, f"exit {r.returncode}\n--- stdout\n{r.stdout}\n--- stderr\n{r.stderr}"
    return r.stdout


def _failed_auth(r: subprocess.CompletedProcess) -> None:
    assert r.returncode != 0 and "password authentication failed" in r.stderr, (r.stdout, r.stderr)


def _assert_converged(st: _Stack, *, admin_null: bool) -> None:
    assert st.sql("SELECT rolsuper FROM pg_roles WHERE rolname = 'otodock'") == "f"
    assert st.sql("SELECT rolsuper FROM pg_roles WHERE rolname = 'otodock_admin'") == "t"
    assert st.sql("SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'otodock_admin'") == ("t" if admin_null else "f")
    assert st.sql("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'otodock'") == "otodock"
    assert st.sql("SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner <> 'otodock'") == "0"
    assert st.sql("SELECT count(*) FROM pg_sequences WHERE schemaname = 'public' AND sequenceowner <> 'otodock'") == "0"
    assert st.sql("SELECT count(*) FROM pg_views WHERE schemaname = 'public' AND viewowner <> 'otodock'") == "0"
    assert st.sql("SELECT count(*) FROM pg_roles WHERE rolname = 'otodock_db_init_tmp'") == "0"
    # The app role must be able to use and create in public, or the proxy's first
    # migration fails with "no schema has been selected to create in". A stock
    # cluster's public belongs to pg_database_owner and follows the database
    # owner; a recreated one must have been given to the app role.
    assert st.sql("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'") in ("pg_database_owner", "otodock")
    assert st.sql("SELECT has_schema_privilege('otodock', 'public', 'USAGE') AND has_schema_privilege('otodock', 'public', 'CREATE')") == "t"
    st.sql("CREATE TABLE otodock_probe (id int); DROP TABLE otodock_probe;", user="otodock")
    # The proxy's own path: TCP, SCRAM, the app password, not a superuser.
    assert _ok(st.tcp_login("otodock", _APP_PW)).strip() == "f"
    # The superuser over the socket needs no password whatever its state.
    assert st.sql("SELECT 1", user="otodock_admin") == "1"


def test_fresh_volume_then_optin_toggle_and_rotation(image):
    """A: fresh volume (admin mode), re-run, opt-in on, opt-in off, rotated app password."""
    st = _Stack(image, bootstrap_user="otodock_admin", script=_script())
    try:
        out = _ok(st.run_init())
        assert "mode=admin" in out and "created role otodock" in out
        assert "no network password on otodock_admin" in out
        assert "otodock_admin rolsuper=t rolpassword_null=t" in out
        _assert_converged(st, admin_null=True)
        _failed_auth(st.tcp_login("otodock_admin", _APP_PW))

        out = _ok(st.run_init())  # re-run: a no-op that still enforces the null
        assert "created role" not in out and "app password set" not in out
        _assert_converged(st, admin_null=True)

        key = "k'e;y-" + uuid.uuid4().hex[:8]
        out = _ok(st.run_init(admin_pw=key))
        assert "network password set from OTODOCK_DB_ADMIN_PASSWORD" in out
        _assert_converged(st, admin_null=False)
        assert _ok(st.tcp_login("otodock_admin", key)).strip() == "t"
        _failed_auth(st.tcp_login("otodock_admin", _APP_PW))

        r = st.run_init(admin_pw=_APP_PW)  # equal to the app password: applied, but warned
        _ok(r)
        assert "WARNING: OTODOCK_DB_ADMIN_PASSWORD equals POSTGRES_PASSWORD" in r.stderr, r.stderr
        assert _ok(st.tcp_login("otodock_admin", _APP_PW)).strip() == "t"

        out = _ok(st.run_init())  # unset again
        assert "no network password on otodock_admin" in out
        _assert_converged(st, admin_null=True)
        _failed_auth(st.tcp_login("otodock_admin", key))
        _failed_auth(st.tcp_login("otodock_admin", _APP_PW))

        new_pw = "rotated-" + uuid.uuid4().hex[:8]
        out = _ok(st.run_init(app_pw=new_pw))
        assert "app password set from POSTGRES_PASSWORD" in out
        assert _ok(st.tcp_login("otodock", new_pw)).strip() == "f"
        _failed_auth(st.tcp_login("otodock", _APP_PW))
        assert st.sql("SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'otodock_admin'") == "t"
    finally:
        st.close()


def test_pre_17_volume_converges_and_survives_a_stale_socket(image):
    """B: a 1.6.1-shaped volume (bootstrap superuser `otodock` owns everything)."""
    st = _Stack(image, bootstrap_user="otodock", script=_script())
    try:
        st.sql(
            "CREATE TABLE t (id serial PRIMARY KEY, v text); CREATE SEQUENCE s;"
            " INSERT INTO t (v) VALUES ('a');",
            user="otodock",
        )
        out = _ok(st.run_init())
        assert "mode=existing" in out and "renamed the bootstrap superuser" in out
        _assert_converged(st, admin_null=True)
        # A stock public schema is left with pg_database_owner: nothing to move.
        assert st.sql("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'") == "pg_database_owner"
        assert st.sql("SELECT tableowner FROM pg_tables WHERE tablename = 't'") == "otodock"
        assert st.sql("SELECT sequenceowner FROM pg_sequences WHERE sequencename = 't_id_seq'") == "otodock"
        assert st.sql("SELECT sequenceowner FROM pg_sequences WHERE sequencename = 's'") == "otodock"
        assert st.sql("SELECT v FROM t", user="otodock") == "a"
        assert st.sql("SELECT oid FROM pg_roles WHERE rolname = 'otodock_admin'") == "10"

        out = _ok(st.run_init())
        assert "mode=admin" in out and "created role" not in out
        _assert_converged(st, admin_null=True)

        # A killed server leaves its socket and lock in the shared volume.
        st.kill_and_start()
        assert st.sql("SELECT 1") == "1"
        out = _ok(st.run_init())
        assert "mode=admin" in out
        _assert_converged(st, admin_null=True)
    finally:
        st.close()


def test_crash_after_the_rename_heals_over_the_socket(image):
    """C: the rename happened, then nothing: no `otodock`, tables owned by the admin."""
    st = _Stack(image, bootstrap_user="otodock", script=_script())
    try:
        st.sql("CREATE TABLE t (id serial PRIMARY KEY, v text);", user="otodock")
        st.sql("CREATE ROLE otodock_db_init_tmp LOGIN SUPERUSER;", user="otodock")
        st.sql("ALTER ROLE otodock RENAME TO otodock_admin;", user="otodock_db_init_tmp")
        # The crash state: the renamed role still answers over TCP to the app password.
        assert _ok(st.tcp_login("otodock_admin", _APP_PW)).strip() == "t"
        assert st.sql("SELECT count(*) FROM pg_roles WHERE rolname = 'otodock'") == "0"

        out = _ok(st.run_init())
        assert "mode=admin" in out and "created role otodock" in out
        _assert_converged(st, admin_null=True)
        assert st.sql("SELECT tableowner FROM pg_tables WHERE tablename = 't'") == "otodock"
        _failed_auth(st.tcp_login("otodock_admin", _APP_PW))
    finally:
        st.close()


def test_tampered_clusters_are_refused_then_converge_once_fixed(image):
    """D: a foreign otodock_admin next to the bootstrap otodock, non-super then super."""
    st = _Stack(image, bootstrap_user="otodock", script=_script())
    try:
        st.sql("CREATE ROLE otodock_admin LOGIN NOSUPERUSER;", user="otodock")
        r = st.run_init()
        assert r.returncode == 1 and "otodock_admin exists but is not a superuser" in r.stderr, r.stderr

        st.sql("ALTER ROLE otodock_admin SUPERUSER;", user="otodock")
        r = st.run_init()
        assert r.returncode == 1 and "otodock is still the bootstrap superuser" in r.stderr, r.stderr
        assert st.sql("SELECT rolsuper FROM pg_roles WHERE rolname = 'otodock'", user="otodock") == "t"

        st.sql("DROP ROLE otodock_admin;", user="otodock")
        out = _ok(st.run_init())
        assert "mode=existing" in out
        _assert_converged(st, admin_null=True)
    finally:
        st.close()


def test_no_superuser_reachable(image):
    """E: `otodock` already demoted by hand, no otodock_admin at all (bootstrap `postgres`)."""
    st = _Stack(image, bootstrap_user="postgres", script=_script())
    try:
        st.sql(
            "CREATE ROLE otodock LOGIN NOSUPERUSER PASSWORD 'wrong';"
            " ALTER DATABASE otodock OWNER TO otodock; CREATE TABLE stranded (id int);",
            user="postgres",
        )
        r = st.run_init()
        assert r.returncode == 1, (r.stdout, r.stderr)
        assert "no superuser is reachable on the socket" in r.stderr and "postgres" in r.stderr, r.stderr

        st.sql("ALTER TABLE stranded OWNER TO otodock;", user="postgres")
        out = _ok(st.run_init())
        assert "mode=appnonsuper" in out
        assert "no superuser role otodock_admin exists" in out
        # The app proof still ran and repaired the app password as `otodock` itself.
        assert "app password set from POSTGRES_PASSWORD" in out
        assert _ok(st.tcp_login("otodock", _APP_PW)).strip() == "f"
        assert "rolpassword_null" not in out  # no superuser-only summary
    finally:
        st.close()


def test_a_recreated_public_schema_is_given_to_the_app_role(image):
    """F: a 1.6.1-shaped volume whose public schema was recreated by hand (a
    restore that dropped and created it), so the bootstrap superuser owns it and
    it carries no USAGE grant. Moving the tables alone leaves the renamed
    superuser holding the schema and the app role unable to create in it."""
    st = _Stack(image, bootstrap_user="otodock", script=_script())
    try:
        st.sql(
            "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
            " CREATE TABLE t (id serial PRIMARY KEY, v text); INSERT INTO t (v) VALUES ('a');"
            " CREATE VIEW tv AS SELECT v FROM t;",
            user="otodock",
        )
        assert st.sql("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'", user="otodock") == "otodock"
        assert st.sql("SELECT nspacl IS NULL FROM pg_namespace WHERE nspname = 'public'", user="otodock") == "t"

        out = _ok(st.run_init())
        assert "mode=existing" in out
        _assert_converged(st, admin_null=True)
        assert st.sql("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'") == "otodock"
        assert st.sql("SELECT viewowner FROM pg_views WHERE viewname = 'tv'") == "otodock"
        assert st.sql("SELECT v FROM t", user="otodock") == "a"

        # A second run finds nothing to move and still proves the schema.
        out = _ok(st.run_init())
        assert "mode=admin" in out
        _assert_converged(st, admin_null=True)
    finally:
        st.close()


def test_an_unusable_public_schema_stops_db_init_with_the_fix(image):
    """G: no superuser is reachable (appnonsuper) and public belongs to another
    role with no grant: the app role owns every table, so the ownership check
    passes, yet it cannot create. db-init stops with the one-line fix instead
    of letting the proxy crash-loop."""
    st = _Stack(image, bootstrap_user="postgres", script=_script())
    try:
        st.sql(
            "CREATE ROLE otodock LOGIN NOSUPERUSER PASSWORD 'wrong';"
            " ALTER DATABASE otodock OWNER TO otodock;"
            " DROP SCHEMA public CASCADE; CREATE SCHEMA public;",
            user="postgres",
        )
        assert st.sql("SELECT has_schema_privilege('otodock', 'public', 'USAGE')", user="postgres") == "f"

        r = st.run_init()
        assert r.returncode == 1, (r.stdout, r.stderr)
        assert "cannot use or create in schema public" in r.stderr, r.stderr
        assert "ALTER SCHEMA public OWNER TO otodock" in r.stderr, r.stderr

        st.sql("ALTER SCHEMA public OWNER TO otodock;", user="postgres")
        out = _ok(st.run_init())
        assert "mode=appnonsuper" in out
        assert "can use and create in schema public" in out
    finally:
        st.close()


# --- what a stack leaves, against a docker of the test's own ------------------
#
# These reach no container engine: PATH holds the fake alone, so a missing fake
# is a FileNotFoundError, never the real binary.

_FAKE_DOCKER = r'''#!{python}
import json, os, sys, time
args = sys.argv[1:]
path = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(path)) if os.path.exists(path) else {"container": {}, "network": {}, "volume": {}}
with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
kinds = {("network", "create"): "network", ("volume", "create"): "volume"}
removes = {("rm", "-f"): "container", ("network", "rm"): "network", ("volume", "rm"): "volume"}
lists = {("ps", "-a"): "container", ("network", "ls"): "network", ("volume", "ls"): "volume"}
head = tuple(args[:2])
if head in kinds:
    state[kinds[head]][args[-1]] = now
elif head == ("run", "-d"):
    state["container"][args[args.index("--name") + 1]] = now
elif head in removes:
    state[removes[head]].pop(args[-1], None)
elif head in lists:
    prefix = next((a.split("=", 1)[1] for a in args if a.startswith("name=")), "")
    print("\n".join(n for n in state[lists[head]] if n.startswith(prefix)))
elif args[0] == "inspect" and "{{.State.Running}}" in args:
    print("true")
elif args[0] == "inspect" or args[1:2] == ["inspect"]:
    kind = "container" if args[0] == "inspect" else args[0]
    print(state[kind].get(args[-1], ""))
elif args[0] != "exec":
    sys.exit(1)
json.dump(state, open(path, "w"))
'''


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    import sys
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(_FAKE_DOCKER.replace("{python}", sys.executable))
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
    assert shutil.which("docker") == str(bin_dir / "docker")
    # This test's own open stacks and saved handlers: a stack another test of the
    # worker left open (one cut by the suite's timeout) changes nothing here.
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_OPEN", [])
    monkeypatch.setattr(module, "_PREVIOUS", {})
    return tmp_path


def _state(world) -> dict:
    import json
    path = world / "state.json"
    return json.loads(path.read_text()) if path.exists() else {"container": {}, "network": {}, "volume": {}}


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_stack_told_to_stop_removes_itself_before_the_process_ends(fake_docker, signum):
    # A run timed out from outside, or a terminal closed: no finally runs.
    import sys
    # The child sets both signals to their default first: a run started under
    # nohup hands its children SIGHUP ignored.
    child = subprocess.Popen(
        [sys.executable, "-c", "import signal, time\nfrom tests.deploy import test_db_init_converge as t\n"
                               "signal.signal(signal.SIGTERM, signal.SIG_DFL)\nsignal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
                               "t._Stack('img', bootstrap_user='otodock_admin', script='true')\n"
                               "print('up', flush=True)\ntime.sleep(120)\n"],
        cwd=str(REPO_ROOT / "proxy"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "up", child.stderr.read()
        assert all(len(v) == 1 for v in _state(fake_docker).values())
        child.send_signal(signum)
        child.wait(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
    assert child.returncode == -signum
    assert _state(fake_docker) == {"container": {}, "network": {}, "volume": {}}


def test_a_stack_closed_puts_the_handlers_back(fake_docker):
    before = signal.getsignal(signal.SIGTERM)
    st = _Stack("img", bootstrap_user="otodock_admin", script="true")
    assert signal.getsignal(signal.SIGTERM) == _on_signal
    assert st.net.startswith(f"{_PREFIX}{_RUN}-{_WORKER}-") and len(st.net.split("-")) == 5
    st.close()
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_signal_the_process_ignores_leaves_the_stack_to_its_test(fake_docker):
    # Under nohup a closed terminal ends nothing: the test goes on and needs its stack.
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        st = _Stack("img", bootstrap_user="otodock_admin", script="true")
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN and list(_PREVIOUS) == [signal.SIGTERM]
        st.close()
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


def test_a_removal_docker_does_not_finish_leaves_the_rest_to_go(fake_docker, monkeypatch):
    st = _Stack("img", bootstrap_user="otodock_admin", script="true")
    real = subprocess.run

    def slow_rm(args, **kw):
        if args[1:3] == ["rm", "-f"]:
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        return real(args, **kw)
    monkeypatch.setattr(subprocess, "run", slow_rm)
    st.close(timeout=1)
    left = _state(fake_docker)
    assert list(left["container"]) == [st.pg] and left["network"] == {} and left["volume"] == {}


def test_a_start_removes_the_stacks_of_runs_that_are_gone_and_keeps_the_others(fake_docker):
    import json
    import sys
    gone_pid = subprocess.Popen([sys.executable, "-c", "pass"])
    gone_pid.wait()
    now = time.time()
    me_born = _process_started(os.getpid())
    runs = {
        "gone": f"{int(now) - 100:08x}{gone_pid.pid:x}",              # its controller ended
        "reused": f"{int(me_born) - 1000:08x}{os.getpid():x}",       # a later process took its number
        "live": _RUN,                                                  # this run
        "other-user": f"{int(now) - 100:08x}1",                        # pid 1: not ours to signal, so alive
    }
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * _UNNAMED_RUN_AGE_S))
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    state = {"container": {}, "network": {}, "volume": {}}
    for label, run in runs.items():
        for kind, what in (("container", "pg"), ("network", "net"), ("volume", "sock")):
            state[kind][f"{_PREFIX}{run}-gw0-{label[:4]}abcd-{what}"] = fresh
    state["network"].update({f"{_PREFIX}0a1b2c3d-net": old, f"{_PREFIX}4e5f6a7b-net": fresh, "otodock-net": old})
    (fake_docker / "state.json").write_text(json.dumps(state))
    removed = _reap_leftovers()
    left = _state(fake_docker)
    for kind in ("container", "network", "volume"):
        names = set(left[kind])
        assert not [n for n in names if runs["gone"] in n or runs["reused"] in n], kind
        assert [n for n in names if runs["live"] in n] and [n for n in names if runs["other-user"] in n], kind
    assert f"{_PREFIX}0a1b2c3d-net" in removed and f"{_PREFIX}4e5f6a7b-net" in left["network"]
    assert "otodock-net" in left["network"]
    # Containers first: a network or a volume a container holds cannot go before it.
    log = [json.loads(line) for line in (fake_docker / "docker.log").read_text().splitlines()]
    removes = [a for a in log if a[:2] in (["rm", "-f"], ["network", "rm"], ["volume", "rm"])]
    assert [a[0] for a in removes[:2]] == ["rm", "rm"] and removes[-1][:2] == ["volume", "rm"]


def test_stacks_closed_in_any_order_leave_the_handlers_as_they_were(fake_docker):
    before = signal.getsignal(signal.SIGTERM)
    first = _Stack("img", bootstrap_user="otodock_admin", script="true")
    second = _Stack("img", bootstrap_user="otodock_admin", script="true")
    first.close()
    assert signal.getsignal(signal.SIGTERM) == _on_signal and _OPEN == [second]
    second.close()
    assert signal.getsignal(signal.SIGTERM) == before and _OPEN == [] and _PREVIOUS == {}


def test_a_start_whose_docker_does_not_answer_goes_on(fake_docker, monkeypatch):
    # The module's first fixture sweeps: a slow daemon must not fail every real test.
    real = subprocess.run

    def silent(args, **kw):
        if args[0] == "docker":
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        return real(args, **kw)
    monkeypatch.setattr(subprocess, "run", silent)
    assert _reap_leftovers() == []
