"""The harness of the update script's tests: a stand-in for the docker CLI,
curl, ip and sleep on PATH, a refusing fake of every command that acts on the
host, the published files the stand-in curl serves, an install folder, and
the readers of what the script ran."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.deploy.fake_docker import host_calls, write_host_fakes

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"
REAL_DOCKER = shutil.which("docker")

# A stand-in for the docker CLI. Every call is logged as a JSON argv line.
# `ps` applies the label filters (and -a) to FAKE_CONTAINERS; `exec` answers
# pg_dump, `psql -tAc` with FAKE_DB_VERSION, FAKE_FLOOR or FAKE_KEYS, and the
# admin command line in the server container: `drain` prints two of the
# verb's lines (FAKE_DRAIN_RC=1: the refusal instead, exit 1; FAKE_DRAIN_HOLD
# names a folder where it writes `started` and waits for `release`), `resume`
# prints its line, `compute` prints FAKE_COMPUTE_LINE and exits FAKE_COMPUTE_RC.
# Any other `exec` fails (exit 97). `run` of the folders' compare (the image's
# Python as the entrypoint, the script by its path in the image or as `-c`
# text) prints FAKE_SPLIT; with none, a `-c` text is run for real on what it
# was fed, and an image named in FAKE_NO_COMPARE has no script of its own
# (exit 2). `compose config --format json` prints FAKE_CONFIG_JSON. `inspect`
# of a container's image answers its `image` (sha256:running by default), of
# FAKE_HEALTH for a health format and
# FAKE_STATUS (running) for a status one; `image inspect` knows
# FAKE_LOCAL_IMAGES; `compose config` runs the real docker when REAL_DOCKER is
# set, else exits FAKE_CONFIG_RC (FAKE_BARE_CONFIG_RC for a call without -f,
# the check of the files in place, which also fails after an up when
# FAKE_REFUSED_AFTER_UP is set: the old files put back); a plain `compose config`, the read of the
# project's name, prints `name: FAKE_PROJECT` (otodock), or fails with
# Compose's own line when FAKE_PARSE_RC says the folder's files do not parse;
# `compose pull` and `compose up` exit
# FAKE_PULL_RC and FAKE_UP_RC (FAKE_UP_RC for the first up only).
# The recover-bin carry: `compose config --volumes` prints FAKE_VOLUMES;
# `inspect` of the mounts prints FAKE_MOUNTS, of the writable layer
# FAKE_SIZE_RW; `diff` prints the bin line when FAKE_DIFF_BIN is set, then
# FAKE_DIFF_FILLER more lines; `version` prints FAKE_API_VERSION (the Docker
# Engine API, 1.51 by default) and `compose version --short`
# FAKE_COMPOSE_VERSION (2.35.1); `exec ... du` prints FAKE_DU_K; `info -f`
# prints FAKE_DOCKER_ROOT; `cp` writes a stand-in archive (FAKE_CP_RC);
# `compose run` logs the bytes it read to FAKE_RUN_LOG (FAKE_RUN_RC). After
# the first `compose up`, `ps` lists FAKE_CONTAINERS_AFTER_UP when it is set
# (the server that up started), after the second FAKE_CONTAINERS_AFTER_UP2
# when that is set; a later up exits FAKE_UP_AGAIN_RC (0). `ps` leaves out a
# container a logged `rm` removed and fills a --format with a container's id
# and name; `inspect` of a status and a start time answers per container
# (`status`, `started`: a never-started one carries Docker's zero time;
# `unreadable` fails it).
# FAKE_ENV_LOG gets the COMPOSE_PROJECT_NAME each `compose` pull, stop, up
# and run saw. `context inspect` prints FAKE_DOCKER_HOST (the daemon's
# endpoint). pg_dump takes FAKE_DUMP_S seconds and exits FAKE_PG_DUMP_RC.
# `inspect` of a restart policy answers per container: its `restart`
# (unless-stopped), its status, its `health` (none) and its service.
# FAKE_ENV_EDIT, a JSON object, edits .env in place at the first `compose`
# call of its "at" step: each of its "replace" pairs, then its "append".
# The recover-bin carry and the folders' compare answer the calls of 2.0.0's
# own script (tests/deploy/fixtures/upgrade-2.0.0.sh).
FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
cs = json.loads(os.environ.get("FAKE_CONTAINERS", "[]"))
if args[:1] == ["version"]:
    print(os.environ.get("FAKE_API_VERSION", "1.51"))
    sys.exit(0)
if args[:1] == ["info"]:
    if "-f" in args:
        print(os.environ.get("FAKE_DOCKER_ROOT", ""))
    sys.exit(0)
if args[:2] == ["context", "inspect"]:
    print(os.environ.get("FAKE_DOCKER_HOST", ""))
    sys.exit(0)
if args[:1] == ["diff"]:
    out = sys.stdout
    if os.environ.get("FAKE_DIFF_BIN"):
        out.write("A /opt/otodock/recover-bin\n")
    for i in range(int(os.environ.get("FAKE_DIFF_FILLER", "3"))):
        out.write(f"A /opt/otodock/proxy/__pycache__/module_{i:06d}.cpython-313.pyc\n")
    sys.exit(0)
if args[:1] == ["cp"]:
    sys.stdout.write("recover-bin/\n" * 10)
    sys.exit(int(os.environ.get("FAKE_CP_RC", "0")))
with open(os.environ["FAKE_LOG"]) as fh:
    logged = [json.loads(line) for line in fh]
ups = sum(1 for a in logged if a[:2] == ["compose", "up"])
removed = {a[-1] for a in logged if a[:1] == ["rm"]}
if ups >= 2 and os.environ.get("FAKE_CONTAINERS_AFTER_UP2"):
    cs = json.loads(os.environ["FAKE_CONTAINERS_AFTER_UP2"])
elif ups >= 1 and os.environ.get("FAKE_CONTAINERS_AFTER_UP"):
    cs = json.loads(os.environ["FAKE_CONTAINERS_AFTER_UP"])
cs = [c for c in cs if c["id"] not in removed]
if args[:1] == ["ps"]:
    want_all = "-a" in args
    labels = [args[i + 1].partition("=")[2] for i, a in enumerate(args) if a == "--filter"]
    fmt = args[args.index("--format") + 1] if "--format" in args else "{{.ID}}"
    for c in cs:
        if not want_all and not c.get("running", True):
            continue
        if all(c["labels"].get(l.partition("=")[0]) == l.partition("=")[2] for l in labels):
            line = fmt.replace("{{.ID}}", c["id"]).replace("{{.Names}}", c.get("name", c["id"]))
            print(re.sub(r'\{\{\.Label "([^"]+)"\}\}', lambda m: c["labels"].get(m.group(1), ""), line))
    sys.exit(0)
if args[:1] == ["exec"]:
    if "du" in args:
        print(os.environ.get("FAKE_DU_K", "8") + "\t/opt/otodock/recover-bin")
        sys.exit(0)
    if "psql" in args and "-tAc" in args:
        sql = args[args.index("-tAc") + 1]
        if "schema_meta" in sql:
            print(os.environ.get("FAKE_DB_VERSION", ""))
        elif "secret_floor" in sql:
            print(os.environ.get("FAKE_FLOOR", ""))
        else:
            print(os.environ.get("FAKE_KEYS", ""))
        sys.exit(0)
    if "pg_dump" in args:
        import time
        time.sleep(float(os.environ.get("FAKE_DUMP_S", "0")))
        print("-- dump of " + args[1])
        sys.exit(int(os.environ.get("FAKE_PG_DUMP_RC", "0")))
    if args[2:4] == ["/opt/otodock/proxy/venv/bin/python", "/opt/otodock/proxy/admin_cli.py"]:
        if args[4] == "compute":
            if os.environ.get("FAKE_COMPUTE_SIGNAL"):
                import signal
                os.kill(os.getppid(), getattr(signal, "SIG" + os.environ["FAKE_COMPUTE_SIGNAL"]))
            print(os.environ.get("FAKE_COMPUTE_LINE", "The compute machine is signed in."))
            sys.exit(int(os.environ.get("FAKE_COMPUTE_RC", "0")))
        if args[4] == "resume":
            print("The platform takes new work again.")
            sys.exit(0)
        if args[4] == "drain" and os.environ.get("FAKE_DRAIN_RC", "0") != "0":
            sys.stderr.write("admin_cli: The server did not answer the drain. It is not running, "
                             "or it is older than 2.0.\n")
            sys.exit(int(os.environ["FAKE_DRAIN_RC"]))
        if args[4] == "drain":
            print("Waiting for open work: 2 turns. Up to 10 minutes.", flush=True)
            hold = os.environ.get("FAKE_DRAIN_HOLD")
            if hold:
                import time
                open(os.path.join(hold, "started"), "w").close()
                for _ in range(600):
                    if os.path.exists(os.path.join(hold, "release")):
                        break
                    time.sleep(0.05)
            print("Nothing is working. New work is held until the platform is back.")
            sys.exit(0)
    sys.stderr.write("fake docker: an exec it does not know: " + " ".join(args) + "\n")
    sys.exit(97)
if args[:1] == ["logs"]:
    print("old server: its last line before the swap")
    sys.exit(0)
if args[:1] == ["inspect"]:
    fmt = args[args.index("-f") + 1] if "-f" in args else ""
    if "RestartPolicy" in fmt:
        c = next((c for c in cs if c["id"] == args[-1]), None)
        if c is None or c.get("unreadable"):
            sys.exit(1)
        status = c.get("status") or ("running" if c.get("running", True) else "exited")
        if isinstance(status, list):   # one state per look, in turn
            looks = os.environ["FAKE_LOG"] + "." + c["id"] + ".looks"
            n = int(open(looks).read()) if os.path.exists(looks) else 0
            open(looks, "w").write(str(n + 1))
            status = status[n % len(status)]
        print(c.get("restart", "unless-stopped"), status, c.get("health", "none"),
              c["labels"].get("com.docker.compose.service", ""))
        sys.exit(0)
    if "StartedAt" in fmt:
        c = next((c for c in cs if c["id"] == args[-1]), None)
        if c is None or c.get("unreadable"):
            sys.exit(1)
        status = c.get("status") or ("running" if c.get("running", True) else "exited")
        started = c.get("started", "2026-10-01T09:00:00.123456789Z")
        print(fmt.replace("{{.State.Status}}", status).replace("{{.State.StartedAt}}", started))
        sys.exit(0)
    if "{{.Image}}" in fmt:
        c = next((c for c in cs if c["id"] == args[-1]), {})
        print(c.get("image", "sha256:running"))
    elif "Mounts" in fmt:
        print("\n".join(os.environ.get("FAKE_MOUNTS", "/opt/otodock/agents").split()))
    elif "SizeRw" in fmt:
        print(os.environ.get("FAKE_SIZE_RW", "4096"))
    elif "Health" in fmt:
        print(os.environ.get("FAKE_HEALTH", "healthy"))
    else:
        print(os.environ.get("FAKE_STATUS", "running"))
    sys.exit(0)
PY = "/opt/otodock/proxy/venv/bin/python"
if args[:1] == ["run"] and PY in args:
    fed = sys.stdin.read()
    image = args[args.index(PY) + 1]
    if "-c" not in args and image in os.environ.get("FAKE_NO_COMPARE", "").split():
        sys.stderr.write("python: can't open file '/opt/otodock/scripts/compose_mounts.py'\n")
        sys.exit(2)
    if os.environ.get("FAKE_SPLIT"):
        print(os.environ["FAKE_SPLIT"])
    elif "-c" in args:
        import subprocess
        done = subprocess.run([sys.executable, "-c", args[args.index("-c") + 1]], input=fed, text=True)
        sys.exit(done.returncode)
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    sys.exit(0 if args[2] in os.environ.get("FAKE_LOCAL_IMAGES", "").split() else 1)
if args[:1] == ["compose"]:
    rest, sub, i = args[1:], None, 0
    while i < len(rest):
        a = rest[i]
        if a in ("-f", "--file", "--env-file", "--project-directory", "-p"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        sub = a
        break
    edit = json.loads(os.environ.get("FAKE_ENV_EDIT", "{}"))
    if sub == edit.get("at") and sum(1 for a in logged if a[:1] == ["compose"] and sub in a) == 1:
        with open(".env", "r+") as fh:
            text = fh.read()
            for old, new in edit.get("replace", {}).items():
                text = text.replace(old, new)
            fh.seek(0)
            fh.write(text + edit.get("append", ""))
            fh.truncate()
    if sub in ("pull", "stop", "up", "run") and os.environ.get("FAKE_ENV_LOG"):
        with open(os.environ["FAKE_ENV_LOG"], "a") as fh:
            fh.write(os.environ.get("COMPOSE_PROJECT_NAME", "-") + "\n")
    if sub == "version":
        if "--short" in args:
            print(os.environ.get("FAKE_COMPOSE_VERSION", "2.35.1"))
        sys.exit(0)
    if sub == "config":
        if os.environ.get("REAL_DOCKER"):
            os.execv(os.environ["REAL_DOCKER"], [os.environ["REAL_DOCKER"], *args])
        if args == ["compose", "config"]:
            if os.environ.get("FAKE_PARSE_RC", "0") != "0":
                sys.stderr.write('service "otodock-compute" has neither an image nor a build context '
                                 'specified: invalid compose project\n')
                sys.exit(int(os.environ["FAKE_PARSE_RC"]))
            print("name: " + os.environ.get("FAKE_PROJECT", "otodock"))
            sys.exit(0)
        if "--images" in args:
            print("\n".join(os.environ.get("FAKE_IMAGES", "").split()))
        if "--volumes" in args:
            print("\n".join(os.environ.get("FAKE_VOLUMES", "").split()))
        if "--format" in args and os.environ.get("FAKE_CONFIG_JSON"):
            print(os.environ["FAKE_CONFIG_JSON"])
        if "-f" not in args:
            if ups and os.environ.get("FAKE_REFUSED_AFTER_UP"):
                sys.exit(1)
            sys.exit(int(os.environ.get("FAKE_BARE_CONFIG_RC", "0")))
        sys.exit(int(os.environ.get("FAKE_CONFIG_RC", "0")))
    if sub == "pull":
        sys.exit(int(os.environ.get("FAKE_PULL_RC", "0")))
    if sub == "run":
        data = sys.stdin.buffer.read()
        with open(os.environ["FAKE_RUN_LOG"], "a") as fh:
            fh.write(json.dumps({"read": len(data), "args": args}) + "\n")
        sys.exit(int(os.environ.get("FAKE_RUN_RC", "0")))
    if sub == "up":
        rc = os.environ.get("FAKE_UP_RC", "0") if ups == 1 else os.environ.get("FAKE_UP_AGAIN_RC", "0")
        sys.exit(int(rc))
sys.exit(0)
'''

# A stand-in for curl: the releases/latest redirect answers FAKE_LATEST_URL;
# a raw.githubusercontent.com URL is served from FAKE_RAW_ROOT/<ref>/<path>
# (when the file is not there: exit 22 with the line curl -fsS prints).
FAKE_CURL = r'''#!/usr/bin/env python3
import os, shutil, sys
args, dest, fmt, url = sys.argv[1:], None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "-o":
        dest = args[i + 1]; i += 2; continue
    if a == "-w":
        fmt = args[i + 1]; i += 2; continue
    if not a.startswith("-"):
        url = a
    i += 1
with open(os.environ["FAKE_CURL_LOG"], "a") as fh:
    fh.write(url + "\n")
def missing():
    sys.stderr.write("curl: (22) The requested URL returned error: 404\n")
    sys.exit(22)
if url.endswith("/releases/latest"):
    if not os.environ.get("FAKE_LATEST_URL"):
        missing()
    sys.stdout.write(os.environ["FAKE_LATEST_URL"])
    sys.exit(0)
prefix = "https://raw.githubusercontent.com/OtoDock/oto-dock/"
root = os.environ.get("FAKE_RAW_ROOT", "")
src = os.path.join(root, url[len(prefix):]) if url.startswith(prefix) and root else ""
if not src or not os.path.isfile(src):
    missing()
shutil.copyfile(src, dest)
'''

# A stand-in for sleep: the seconds asked for are logged, none are slept.
FAKE_SLEEP = '#!/bin/sh\necho "$*" >> "${FAKE_SLEEP_LOG:-/dev/null}"\n'

# A stand-in for `ip -o -4 addr show`: one line per address in FAKE_IP_ADDRS,
# each call logged to FAKE_IP_LOG.
FAKE_IP = r'''#!/usr/bin/env python3
import os, sys
with open(os.environ.get("FAKE_IP_LOG", os.devnull), "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\n")
for n, a in enumerate(os.environ.get("FAKE_IP_ADDRS", "127.0.0.1").split(), 1):
    print(f"{n}: eth{n}    inet {a}/24 brd 0.0.0.0 scope global eth{n}\\       valid_lft forever")
'''

PG = {"id": "pg-t2", "labels": {"com.docker.compose.project": "otodock",
                                "com.docker.compose.service": "otodock-postgres"}}
PROXY = {"id": "proxy-t2", "labels": {"com.docker.compose.project": "otodock",
                                      "com.docker.compose.service": "otodock-proxy"}}
PHONE = {"id": "phone-t2", "labels": {"com.docker.compose.project": "otodock",
                                      "com.docker.compose.service": "otodock-phone"}}
COLLABORA = {"id": "collabora-t2", "labels": {"com.docker.compose.project": "otodock",
                                             "com.docker.compose.service": "collabora"}}
# What a docker compose up leaves: a server it created (a new id) that
# started, or one it created that never ran (Docker's zero start time).
NEVER = "0001-01-01T00:00:00Z"
NEW_PROXY = dict(PROXY, id="proxy-new", name="otodock-otodock-proxy-1")
NEVER_PROXY = dict(NEW_PROXY, running=False, status="created", started=NEVER)
# A community MCP's container: another compose project, a name free to say anything.
EVIL_PG = {"id": "evil-pg", "labels": {"com.docker.compose.project": "otodock-x-mcp-otodock-postgres",
                                       "com.docker.compose.service": "otodock-postgres"}}

# The admin command line as the script runs it in the server container.
ADMIN_CLI = ["/opt/otodock/proxy/venv/bin/python", "/opt/otodock/proxy/admin_cli.py"]

OLD_EXAMPLE = "PROXY_PORT=8400\nDASHBOARD_PUBLIC_URL=http://localhost:8400\n"
NEW_EXAMPLE = OLD_EXAMPLE + (
    "# OTO_PHONE_BIND=\nPROXY_BIND_IP=\nTRUSTED_PROXY=\nADMISSION_QUEUE_WAIT_S=30\n"
)

SECRET_ENV = (
    "# OtoDock configuration\n"
    "POSTGRES_PASSWORD=placeholder-db\n"
    "\n"
    "#OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n"
    "#TRUSTED_PROXY=\n"
    "PROXY_API_KEY=placeholder-api\n"
    "JWT_SECRET=placeholder-jwt\n"
)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def fakebin(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    _write_exec(b / "docker", FAKE_DOCKER)
    _write_exec(b / "curl", FAKE_CURL)
    _write_exec(b / "ip", FAKE_IP)
    _write_exec(b / "sleep", FAKE_SLEEP)
    write_host_fakes(b)
    yield b
    assert host_calls(b) == [], "a script reached a command that acts on the host"


@pytest.fixture
def raw(tmp_path):
    """The published files the fake curl serves: v2.0.0's example, v2.1.0's release."""
    root = tmp_path / "raw"
    (root / "v2.0.0").mkdir(parents=True)
    (root / "v2.0.0" / "config.env.example").write_text(OLD_EXAMPLE)
    rel = root / "v2.1.0"
    rel.mkdir()
    (rel / "docker-compose.yml").write_text("# the 2.1.0 base file\n")
    (rel / "docker-compose.phone.yml").write_text("# the 2.1.0 phone overlay\n")
    (rel / "config.env.example").write_text(NEW_EXAMPLE)
    return root


@pytest.fixture
def candidate(tmp_path):
    """A --compose-dir holding the real compose pair of this tree."""
    d = tmp_path / "candidate"
    d.mkdir()
    for name in ("docker-compose.yml", "docker-compose.phone.yml"):
        shutil.copy2(REPO / name, d / name)
    (d / "config.env.example").write_text(NEW_EXAMPLE)
    return d


def _install(tmp_path, env_text: str, *, phone_file: bool = True, override: str | None = None) -> Path:
    inst = tmp_path / "otodock"
    inst.mkdir()
    (inst / ".env").write_text(env_text)
    (inst / ".env").chmod(0o600)
    (inst / "docker-compose.yml").write_text(
        "services:\n  otodock-proxy:\n    image: ghcr.io/otodock/otodock-proxy:${OTODOCK_VERSION:-2.0.0}\n")
    if phone_file:
        (inst / "docker-compose.phone.yml").write_text("# the 2.0.0 phone overlay\n")
    if override is not None:
        (inst / "docker-compose.override.yml").write_text(override)
    return inst


def _env(tmp_path, fakebin, containers=(PG, PROXY), real_config=False, **extra) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("POSTGRES_", "OTODOCK_", "COMPOSE_", "OTO_"))}
    env.update({
        "PATH": f"{fakebin}:{env.get('PATH', '/usr/bin:/bin')}",
        "FAKE_CONTAINERS": json.dumps(list(containers)),
        "FAKE_LOG": str(tmp_path / "docker.log"),
        "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
        "FAKE_RAW_ROOT": str(tmp_path / "raw"),
        "FAKE_RUN_LOG": str(tmp_path / "run.log"),
        "FAKE_SLEEP_LOG": str(tmp_path / "sleep.log"),
    })
    if real_config:
        env["REAL_DOCKER"] = REAL_DOCKER
    env.update(extra)
    return env


def _run(inst, tmp_path, fakebin, *args, containers=(PG, PROXY), real_config=False, **extra):
    return subprocess.run(
        ["bash", str(SCRIPTS / "upgrade.sh"), *args], cwd=inst,
        env=_env(tmp_path, fakebin, containers, real_config, **extra),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )


def _calls(tmp_path) -> list[list[str]]:
    log = tmp_path / "docker.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _compose_subcommands(tmp_path) -> list[str]:
    return [" ".join(a[1:3]) for a in _calls(tmp_path) if a[:1] == ["compose"]]


def _changes(tmp_path) -> list[list[str]]:
    """Every docker call that changes something: the read-only psql SELECTs
    (the database's version, the key fingerprints) are not among them."""
    return [a for a in _calls(tmp_path)
            if not (a[:1] == ["exec"] and "psql" in a and "-tAc" in a) and a[:1] != ["inspect"]]


def _did(tmp_path, sub: str) -> bool:
    return any(a[:1] == ["compose"] and sub in a for a in _calls(tmp_path))


def _tree(inst: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in inst.iterdir() if p.is_file()}


def _snapshots(inst: Path) -> list[Path]:
    return sorted((inst / "backups").glob("upgrade-*")) if (inst / "backups").is_dir() else []


def _compose_available() -> bool:
    if REAL_DOCKER is None:
        return False
    r = subprocess.run([REAL_DOCKER, "compose", "version"], capture_output=True, timeout=30)
    return r.returncode == 0


needs_compose = pytest.mark.skipif(not _compose_available(), reason="docker compose is not installed")


def _plain_env(**extra) -> dict[str, str]:
    """PATH and HOME only: no shell variable of the host reaches the compose loader."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"), **extra}

PHONE_LINE = "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml\n"


def _said(r) -> str:
    return " ".join(r.stderr.split())


def _order(tmp_path) -> list[str]:
    """pull, carry, drain, dump, renew, stop, up (and resume) as they ran:
    `docker cp` and `compose run` are the two ends of one pipeline (they start
    together), so either is "carry"; drain and resume are the admin command
    line's verbs run in the server container, a quiet drain asked again while
    the database is copied is "renew"."""
    steps: list[str] = []
    for a in _calls(tmp_path):
        if a[:1] == ["cp"]:
            step = "carry"
        elif a[:1] == ["exec"] and "pg_dump" in a:
            step = "dump"
        elif a[:1] == ["exec"] and a[2:4] == ADMIN_CLI:
            step = "renew" if "--quiet" in a else a[4]
        elif a[:1] == ["compose"]:
            step = next((s for s in ("pull", "run", "stop", "up") if s in a), "")
        else:
            step = ""
        step = "carry" if step == "run" else step
        if step and (not steps or steps[-1] != step):
            steps.append(step)
    return steps


def _admin(tmp_path) -> list[list[str]]:
    """Every admin command line call the script ran in a container."""
    return [a for a in _calls(tmp_path) if a[:1] == ["exec"] and a[2:4] == ADMIN_CLI]


def _words(text: str) -> str:
    return " ".join(text.split())


COMPUTE = {"id": "compute-t2", "labels": {"com.docker.compose.project": "otodock",
                                          "com.docker.compose.service": "otodock-compute"}}
