"""The upgrade run: the previous release by the README with data in it, then
``upgrade.sh`` to the candidate, then turns on the old chats. A release condition."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

from lib.chat import assistant_text, script
from lib.key import Key
from lib.person import Http
from lib.scenario import CheckFailed, check, scenario
from run import ENGINES
from scenarios import (
    s10_install,
    s20_turns,
    s30_automation,
    s50_machine,
    s55_continuity,
    s70_compute,
)

# The disk cap makes a first boot slower than the script's default wait.
HEALTH_WAIT_S = 900
# An agent's choice of one of the owner's accounts of a tool, as the previous release
# keeps it. A fresh install has no tool that takes a person's own account, so the row
# is written in the database, in the previous release's columns.
ACCOUNT_TOOL, ACCOUNT_LABEL = "rig-mail", "rig-work"
# What upgrade.sh says from a release that cannot wait, what it says when it
# waits, and the line of the swap.
WAITS, SWAP = "waiting for open work", "docker compose up -d --remove-orphans)"


def _sql(ctx, query: str) -> str:
    ctx.require_rig()
    return ctx.sql(query)


def _rows_before(ctx) -> dict:
    return {name: len(ctx.owner.rows(chat)) for name, chat in ctx.state["chats"].items()}


@scenario("old-install", layer="upgrade", needs_rig=True)
def old_install(ctx):
    """The previous release, installed by the README, answers."""
    status, body = Http(ctx.base).call("GET", "/health", timeout=10)
    check(status == 200 and body.get("status") == "ok", f"/health answered {status}")
    ctx.state["old_build"] = body.get("build")
    return f"build {body.get('build')}"


@scenario("old-wizard", layer="upgrade", needs=("old-install",), needs_rig=True)
def old_wizard(ctx):
    """The wizard on the previous release."""
    s10_install.wizard(ctx)


@scenario("old-people", layer="upgrade", needs=("old-wizard",), needs_rig=True)
def old_people(ctx):
    """A creator and a member on the previous release."""
    s10_install.sign_in(ctx)


@scenario("old-account", layer="upgrade", needs=("old-people",), needs_rig=True)
def old_account(ctx):
    """An agent bound to one of the owner's accounts of a tool on the previous release."""
    _sql(ctx, "INSERT INTO agent_account_bindings (user_sub, mcp_name, agent_name, account_label, set_at) "
              f"SELECT sub, '{ACCOUNT_TOOL}', '{ctx.agent}', '{ACCOUNT_LABEL}', now()::text FROM users "
              f"WHERE email = '{ctx.email('owner')}'")
    rows = _sql(ctx, f"SELECT count(*) FROM agent_account_bindings WHERE mcp_name = '{ACCOUNT_TOOL}'")
    check(rows == "1", f"the binding's rows: {rows}")


@scenario("old-engines", layer="upgrade", needs=("old-wizard",), needs_rig=True)
def old_engines(ctx):
    """The scripted engines on the previous release."""
    s10_install.engines(ctx)


@scenario("old-chats", layer="upgrade", needs=("old-engines",), needs_rig=True)
def old_chats(ctx):
    """Chats on each engine, headless, and a Codex terminal."""
    for word in ENGINES:
        s20_turns._headless_turn(ctx, word)
    s20_turns._terminal_turn(ctx, "codex")


@scenario("old-tasks", layer="upgrade", needs=("old-engines",), needs_rig=True)
def old_tasks(ctx):
    """A run-when-asked task that has run, and a schedule waiting."""
    s30_automation.task(ctx)
    engine, model = ENGINES["claude"]
    made = ctx.owner.ok("POST", "/v1/tasks/scheduled", {
        "name": "Rig schedule", "agent": ctx.agent, "prompt": "Say hello.", "schedule": "0 3 1 1 *",
        "notification_mode": "none", "layer": engine, "model": model})
    ctx.state["schedule_id"] = made.get("task_id") or made.get("id")


@scenario("old-app", layer="upgrade", needs=("old-engines",), needs_rig=True)
def old_app(ctx):
    """An app deployed on the previous release."""
    s30_automation.app(ctx)


@scenario("old-machine", layer="upgrade", needs=("old-engines",), needs_rig=True)
def old_machine(ctx):
    """A paired machine on the previous release, with the pairing rewrite it needs, and a turn."""
    detail = s50_machine.pair_linux(ctx, rewrite_for_plain_http=True)
    s20_turns._headless_turn(ctx, "claude", target=ctx.state["machine_id"])
    return detail


def _definition(ctx, service: str) -> tuple[str, str]:
    """A service's running container and the compose definition it was made from
    (its config hash label): the second says whether an update recreated it."""
    container = ctx.compose("ps", "-q", service, timeout=60).stdout.strip().splitlines()
    check(container, f"no {service} container runs")
    label = ctx.docker("inspect", "-f", '{{index .Config.Labels "com.docker.compose.config-hash"}}', container[0])
    check(label.returncode == 0, f"{service}'s container was not read: {label.stderr[-200:]}")
    return container[0], label.stdout.strip()


@scenario("old-collabora", layer="upgrade", needs=("old-install",), needs_rig=True)
def old_collabora(ctx):
    """Collabora's container on the previous release, kept for the comparison after the update."""
    ctx.state["collabora_before"] = list(_definition(ctx, "collabora"))
    return f"definition {ctx.state['collabora_before'][1][:12]}"


# Files of the previous release in the two folders the working-files window ages, each
# modified two years back. Their change time is the plant's, which keeps them by
# itself: the grace the sweep reports is the claim's proof, the files its witnesses.
OLD_FILES = ("workspace/uploads/photos/rig-old-photo.jpg", "workspace/uploads/files/rig-old-file.txt")
TWO_YEARS_S = 2 * 365 * 86400


def _old_file_paths(ctx) -> list[str]:
    return [f"/opt/otodock/agents/{ctx.agent}/users/{ctx.owner.username}/{rel}" for rel in OLD_FILES]


@scenario("old-working-files", layer="upgrade", needs=("old-people",), needs_rig=True)
def old_working_files(ctx):
    """A photo and a file upload on the previous release, each modified two years ago."""
    when = int(time.time()) - TWO_YEARS_S
    for path in _old_file_paths(ctx):
        done = ctx.proxy_exec(f"mkdir -p {shlex.quote(str(Path(path).parent))} && printf old > {shlex.quote(path)} "
                              f"&& touch -d @{when} {shlex.quote(path)}", timeout=60)
        check(done.returncode == 0, f"{path} was not made: {done.stderr[-200:]}")


# The days a key is asked to last on the previous release. A release that mints keys
# with no expiry ignores the field; the expiry the release answers is what is kept.
KEY_DAYS = 30


@scenario("old-trigger-key", layer="upgrade", needs=("old-people",), needs_rig=True)
def old_trigger_key(ctx):
    """A trigger and a triggers key minted as the previous release mints one, with the
    expiry that release gives it (none where it gives none)."""
    owner = ctx.owner
    slug = f"rig-old-trigger-{int(time.time())}"
    made = owner.ok("POST", "/v1/triggers", {"name": "Rig old trigger", "agent": ctx.agent, "scope": "user", "slug": slug,
                                             "notify": {"enabled": True, "severity": "info", "title": f"Fired {slug}",
                                                        "body": "From the old key."}})
    key = owner.ok("POST", "/v1/user-api-keys", {"name": slug, "permissions": ["triggers"], "expires_in_days": KEY_DAYS})
    check(key.get("key") and key.get("id") is not None, f"the previous release's key: {sorted(key)}")
    ctx.state["old_trigger"] = {"path": made.get("webhook_path") or f"/v1/webhooks/user/{owner.username}/{slug}",
                                "key": key["key"], "id": key["id"], "expires_at": key.get("expires_at")}
    status, _ = Key(ctx.base, key["key"]).call("POST", ctx.state["old_trigger"]["path"], {"source": "the old release"})
    check(status < 300, f"the key's fire on the previous release answered {status}")
    return f"trigger {slug}, key {key.get('prefix', '')}, expires {key.get('expires_at') or 'never'}"


@scenario("upgrade-script", layer="upgrade", needs=("old-chats",), needs_rig=True)
def upgrade_script(ctx):
    """scripts/upgrade.sh moves the install to the candidate."""
    ctx.require_rig()
    ctx.state["rows_before"] = _rows_before(ctx)
    candidate = Path(ctx.candidate_dir)
    shutil.copy(candidate / "scripts" / "upgrade.sh", ctx.install_dir / "upgrade.sh")
    code, said = _update(ctx, candidate, "upgrade-script.log")
    check(code == 0, f"upgrade.sh exited {code}: {said[-500:]}")
    check(WAITS in said and SWAP in said and said.index(WAITS) < said.index(SWAP),
          f"the wait for open work comes before the swap: {said[-500:]}")
    http = Http(ctx.base)

    def healthy():
        try:
            status, body = http.call("GET", "/health", timeout=5)
        except OSError:
            return None
        # The candidate can answer before it takes work: the old chats' turns
        # wait until it does.
        return body if status == 200 and body.get("status") == "ok" and body.get("ready") else None
    body = http_wait(ctx, healthy, timeout=1800.0)
    check(body.get("build") != ctx.state["old_build"], f"the build did not change: {body}")
    # The update's own start, read before the rig's next step starts the containers again;
    # judged by its own scenario, so a log that cannot be read fails that one alone.
    try:
        ctx.state["update_build_lines"] = s10_install.build_lines(ctx)
    except CheckFailed as unread:
        ctx.state["update_build_lines"] = {"the update's logs": [str(unread)]}
    s70_compute._healthy(ctx)
    signed = s70_compute._signed_in(ctx, wait_s=600)
    check(signed == "The compute machine is signed in.", f"the compute machine did not sign in: {signed!r}")
    ctx.people.clear()
    return f"build {body.get('build')}"


def _update(ctx, candidate: Path, log_name: str) -> tuple[int, str]:
    log = ctx.run_dir / log_name
    with log.open("w") as out:
        done = subprocess.run(["bash", "upgrade.sh", "--to", ctx.upgrade_target, "--compose-dir", str(candidate)],
                              cwd=ctx.install_dir, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              timeout=1500, check=False, env={**os.environ, "OTODOCK_UPGRADE_WAIT_S": str(HEALTH_WAIT_S)})
    return done.returncode, log.read_text()


def http_wait(ctx, probe, *, timeout: float = 300.0):
    from lib.person import Person
    return Person(ctx.base, "", "").wait_until("the upgraded install to answer", probe, timeout=timeout, every=5)


@scenario("after-tools-first-chat", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_tools_first_chat(ctx, broken: bool = False):
    """The first chat after the update answers its tools from no answer the previous
    release saved: a tool's saved answers are kept under its version, and a tool that
    ships with the platform takes the platform's version too. So the first chat starts
    the tool's program and keeps a new answer (one the previous release did not have),
    and the next chat starts none until a call. Broken: no new answer is expected."""
    from lib.tools import programs_of, stand_ins_of
    from scenarios import s73_tools_on_demand as tools
    engine, model = ENGINES["claude"]
    before = _kept_answers(ctx, tools.TOOL)
    seen, new = {}, set()
    for which in ("first", "second"):
        tools._quiet(ctx, "")
        chat = ctx.owner.chat(ctx.agent, engine=engine, model=model, text="Say hello. " + script({"text": "Hello."}))
        try:
            chat.wait_done()
            seen[which] = tools._lines(ctx, "")
        finally:
            chat.close()
        if which == "first":
            deadline = time.monotonic() + KEPT_WAIT_S
            while not (new := _kept_answers(ctx, tools.TOOL) - before) and time.monotonic() < deadline:
                time.sleep(2)
    second = programs_of(seen["second"], tools.TOOL)
    check(bool(new) is not broken, f"the first chat after the update kept {len(new)} new answer(s) of {tools.TOOL} "
                                   f"beside the previous release's {len(before)}")
    check(not second, f"the second chat started {tools.TOOL} before any call: {second[:2]}")
    check(stand_ins_of(seen["second"]), f"the second chat holds no stand-in of {tools.TOOL}")
    return (f"the first chat started {tools.TOOL} and kept a new answer beside the previous release's "
            f"{len(before)}, the second started none")


# How long a first chat's tool takes to have its answers kept after the turn.
KEPT_WAIT_S = 30.0


def _kept_answers(ctx, tool: str) -> set[str]:
    """The keys (fingerprints) of the answers of ``tool`` kept for the owner on the
    agent (``mcp_tool_listings``): one per version and environment of the tool."""
    found = ctx.sql(f"SELECT fingerprint FROM mcp_tool_listings WHERE agent_name = '{ctx.agent}' "
                    f"AND person = '{ctx.owner.username}' AND server_name = '{tool}'")
    return {line.strip() for line in (found or "").splitlines() if line.strip()}


@scenario("after-start-builds-nothing", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_start_builds_nothing(ctx, broken: bool = False):
    """The update's start built no tool and held no work for one: its image carries the
    tools' environments, so the proxy names nothing to prepare, and /health says the
    tools are ready. The compute machine beside the platform runs no reconcile of its
    own: its log has nothing to read here. Broken: the proxy's line is expected."""
    return s10_install.builds_nothing(ctx, broken, built=ctx.state["update_build_lines"])


@scenario("after-status", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_status(ctx):
    """The admin command answers busy or idle on the upgraded install."""
    done = ctx.admin("status")
    check(done.returncode == 0 and done.stdout.startswith(("Idle", "Busy")), f"status: {done.stdout!r} {done.stderr[-300:]!r}")
    return done.stdout.strip()


@scenario("after-rows", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_rows(ctx):
    """Every old chat keeps every row."""
    now = _rows_before(ctx)
    for name, count in ctx.state["rows_before"].items():
        check(now.get(name, 0) >= count, f"{name} had {count} rows and now has {now.get(name)}")


def _after_turn(ctx, name: str, word: str, *, terminal: bool = False, target: str = "") -> None:
    engine, model = ENGINES[word]
    chat_id = ctx.state["chats"][name]
    before = len(ctx.owner.rows(chat_id))
    chat = ctx.owner.chat(ctx.agent, engine=engine, model=model, chat_id=chat_id, text="Again, after the upgrade.",
                          terminal=terminal, target=target)
    try:
        if terminal:
            chat.attach_terminal()
            rows = chat.wait_rows("the old terminal's new answer", lambda r: len(r) > before + 1, timeout=180)
        else:
            chat.wait_done()
            rows = chat.rows()
    finally:
        chat.close()
    shown = [(r.get("role"), (r.get("content") or "")[:120]) for r in rows[before:]]
    check(len(rows) > before and rows[-1].get("role") != "user",
          f"{name} answered after the upgrade: {len(rows)} rows, {before} before: {shown}")


@scenario("after-account", layer="upgrade", needs=("upgrade-script", "old-account"), needs_rig=True)
def after_account(ctx):
    """The previous release's account binding is the default of a set of one."""
    row = _sql(ctx, "SELECT b.is_default, (SELECT count(*) FROM agent_account_bindings o WHERE o.user_sub = b.user_sub "
                    "AND o.mcp_name = b.mcp_name AND o.agent_name = b.agent_name) FROM agent_account_bindings b "
                    f"WHERE b.mcp_name = '{ACCOUNT_TOOL}' AND b.account_label = '{ACCOUNT_LABEL}'")
    check(row == "t|1", f"the binding after the upgrade (default, the set's size): {row or 'gone'}")
    keys = _sql(ctx, "SELECT count(*) FROM pg_constraint WHERE conname = 'agent_account_bindings_set_key'")
    check(keys == "1", "the table is keyed by the set, each account once")
    return "the default of a set of one"


@scenario("after-turn-claude", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_turn_claude(ctx):
    """An old Claude Code chat takes a new turn."""
    _after_turn(ctx, "headless-claude", "claude")


@scenario("after-turn-codex", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_turn_codex(ctx):
    """An old Codex chat takes a new turn."""
    _after_turn(ctx, "headless-codex", "codex")


@scenario("after-turn-direct", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_turn_direct(ctx):
    """An old Direct LLM chat takes a new turn."""
    _after_turn(ctx, "headless-direct", "direct")


@scenario("after-terminal-codex", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_terminal_codex(ctx):
    """An old Codex terminal takes a new turn."""
    _after_turn(ctx, "terminal-codex", "codex", terminal=True)


@scenario("after-task", layer="upgrade", needs=("upgrade-script", "old-tasks"), needs_rig=True)
def after_task(ctx):
    """The old task runs, and the schedule is still there."""
    owner = ctx.owner
    started = owner.ok("POST", f"/v1/tasks/{ctx.state['task_id']}/run")
    run = s30_automation.wait_run_ended(owner, started["run_id"])
    check(run["status"] == "completed", f"the run ended {run['status']}")
    check(owner.ok("GET", f"/v1/tasks/{ctx.state['schedule_id']}"), "the schedule survives")


@scenario("after-app", layer="upgrade", needs=("upgrade-script", "old-app"), needs_rig=True)
def after_app(ctx):
    """The old app still answers."""
    status, _ = ctx.owner.call("GET", f"/v1/apps/{ctx.state['app_id']}")
    check(status == 200, f"the app answered {status}")


@scenario("after-member", layer="upgrade", needs=("upgrade-script", "old-people"), needs_rig=True)
def after_member(ctx):
    """The member signs in after the upgrade."""
    check(ctx.person("member").me.get("role") == "member", "the member's role")


@scenario("after-machine", layer="upgrade", needs=("upgrade-script", "old-machine"), needs_rig=True)
def after_machine(ctx):
    """The machine comes back, updates itself, and an old chat takes a turn on it."""
    owner = ctx.owner
    versions = (Path(ctx.candidate_dir) / "VERSIONS.md").read_text().splitlines()
    version = next((v.split("=", 1)[1] for v in versions if v.startswith("SATELLITE_VERSION=")), "")

    def current():
        row = owner.ok("GET", f"/v1/admin/remote-machines/{ctx.state['machine_id']}")
        online = row.get("connected") or row.get("status") == "online" or row.get("online")
        return row if online and (not version or row.get("satellite_version") == version) else None
    row = owner.wait_until(f"the machine on satellite {version}", current, timeout=480, every=10)
    _after_turn(ctx, "headless-claude-machine", "claude", target=ctx.state["machine_id"])
    return f"satellite {row.get('satellite_version')}"


# The credential exit's packages, which a satellite's update installs beside its own
# (``satellite/requirements-exit.txt``) and which its own lock does not hold.
EXIT_PACKAGES = ("httpx", "h11", "cryptography")


@scenario("after-machine-exit-packages", layer="upgrade", needs=("upgrade-script", "after-machine"), needs_rig=True)
def after_machine_exit_packages(ctx, broken: bool = False):
    """The updated satellite installs the credential exit's packages into its own
    environment at its first start (the update ran the previous release's code, which
    knows its own lock alone), in the background. Broken: once they import, a package no
    lock names is expected too."""
    from run import rig_home
    ctx.require_rig()
    python = rig_home() / ".oto-dock" / "satellite" / "venv" / "bin" / "python"

    def imports(names) -> bool:
        done = subprocess.run([str(python), "-c", "import " + ", ".join(names)], capture_output=True, text=True,
                              timeout=60, check=False)
        return done.returncode == 0
    ctx.owner.wait_until(f"{', '.join(EXIT_PACKAGES)} in the satellite's environment", lambda: imports(EXIT_PACKAGES),
                         timeout=600, every=10)
    if broken:
        check(imports((*EXIT_PACKAGES, "rig_no_such_package")), "a package no lock names is not in the environment")
    return f"{', '.join(EXIT_PACKAGES)} import in the updated satellite's environment"


@scenario("after-collabora", layer="upgrade", needs=("upgrade-script", "old-collabora"), needs_rig=True)
def after_collabora(ctx, broken: bool = False):
    """Collabora runs on the candidate's definition after the update. The update stops
    it before the swap, whose open documents save to the server still running: where
    the two releases define it alike, the same container runs again; where they differ,
    it was recreated from the candidate's definition on this host's Docker. Broken: the
    other of the two is expected (a recreate where they agree, the old container where
    they differ)."""
    container, running = _definition(ctx, "collabora")
    wanted = ctx.compose("config", "--hash", "collabora", timeout=60).stdout.split()
    check(len(wanted) == 2, f"the candidate's definition of collabora was not read: {wanted}")
    before_container, before_definition = ctx.state["collabora_before"]
    check(running == wanted[1], f"collabora runs the definition {running[:12]}, not the candidate's {wanted[1][:12]}")
    changed = before_definition != wanted[1]
    recreated = container != before_container
    check(recreated is (changed is not broken),
          f"collabora's container is {'a new one' if recreated else 'the previous release'}'s "
          f"while its definition {'changed' if changed else 'did not change'}")
    state = ctx.docker("inspect", "-f", "{{.State.Status}} {{.RestartCount}}", container).stdout.split()
    check(state[:1] == ["running"], f"collabora is {state}")
    engine = ctx.docker("version", "-f", "{{.Server.Version}}").stdout.strip()
    how = "recreated from the candidate's definition" if changed else "the same container, running again"
    return f"Docker {engine}: collabora {how}, {state[1:]} restarts"


def roll_tags(version: str) -> tuple[str, str]:
    """Two tags for the candidate's own images, on this host only, to update between:
    from 2.0 on an update waits. They sort above ``version``, the candidate's own: its
    database says that version, and upgrade.sh refuses a tag under it as a downgrade
    (a release's own rc tags sort under the release). The second is relabelled, so its
    image differs and the swap is real."""
    major, minor, patch = (int(n) for n in version.split("-")[0].split(".")[:3])
    after = f"{major}.{minor}.{patch + 1}"
    return f"{after}-rc91", f"{after}-rc92"


def _roll_tags(ctx) -> tuple[str, str]:
    done = subprocess.run(["bash", str(Path(ctx.candidate_dir) / "scripts" / "versions.sh"), "OTODOCK_VERSION"],
                          capture_output=True, text=True, timeout=30, check=False)
    check(done.returncode == 0 and done.stdout.strip(), f"the candidate's version was not read: {done.stderr[-200:]}")
    return roll_tags(done.stdout.strip())


def _tag_the_build(ctx, new_tag: str, *, relabel: bool) -> None:
    current = ctx.env_value("OTODOCK_VERSION")
    images = ctx.compose("config", "--images", timeout=60).stdout.split()
    for image in [i for i in images if i.endswith(f":{current}")]:
        target = f"{image.rsplit(':', 1)[0]}:{new_tag}"
        if relabel:
            done = subprocess.run(["docker", "build", "-q", "-t", target, "-"], capture_output=True, text=True,
                                  input=f"FROM {image}\nLABEL rig.rolling={new_tag}\n", timeout=300, check=False)
        else:
            done = subprocess.run(["docker", "tag", image, target], capture_output=True, text=True,
                                  timeout=60, check=False)
        check(done.returncode == 0, f"{target} was not made: {done.stderr[-300:]}")


def _on_the_first_tag(ctx) -> str:
    """The install on the first of the two tags, what an update from a 2.0 build starts
    from; the second, to update to."""
    roll_from, roll_to = _roll_tags(ctx)
    _tag_the_build(ctx, roll_from, relabel=False)
    _tag_the_build(ctx, roll_to, relabel=True)
    env = ctx.install_dir / ".env"
    lines = [f"OTODOCK_VERSION={roll_from}" if ln.startswith("OTODOCK_VERSION=") else ln
             for ln in env.read_text().splitlines()]
    env.write_text("\n".join(lines) + "\n")
    done = ctx.compose("up", "-d", "--remove-orphans", timeout=HEALTH_WAIT_S)
    check(done.returncode == 0, f"the first tag did not come up: {done.stderr[-300:]}")
    http = Http(ctx.base)
    http_wait(ctx, lambda: http.call("GET", "/health", timeout=5)[0] == 200)
    # The start's hold ends after the compute machine's sessions are adopted, not
    # at the first health answer: a chat sent before is refused as an update.
    s70_compute._signed_in(ctx)
    ctx.people.clear()
    return roll_to


def _proxy_image(ctx) -> str:
    return ctx.compose("images", "-q", "otodock-proxy", timeout=60).stdout.strip()


@scenario("after-compute", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_compute(ctx, broken: bool = False):
    """The updated install's compute service runs a Claude Code chat, a Codex chat and
    a new chat's pre-warm, never the proxy. Broken: a session is expected in the proxy."""
    return s70_compute.compute_sessions(ctx, broken=broken)


@scenario("after-direct-tools-on-compute", layer="upgrade", needs=("upgrade-script", "old-chats"), needs_rig=True)
def after_direct_tools_on_compute(ctx, broken: bool = False):
    """On the updated install a Direct LLM chat's stdio tool runs on the compute service
    and in no other container. Broken: the tool is expected in the proxy's."""
    from claims import c40_direct_compute
    return c40_direct_compute.direct_tools_on_compute(ctx, broken=broken)


@scenario("after-working-files-wait", layer="upgrade", needs=("upgrade-script", "old-working-files"), needs_rig=True)
def after_working_files_wait(ctx, broken: bool = False):
    """The working-files window waits 30 days after the update: a sweep run now says so
    and removes nothing, and the previous release's old uploads are there. Broken: the
    sweep is expected to wait for nothing."""
    from datetime import datetime, timedelta, timezone
    answer = ctx.owner.ok("POST", "/v1/admin/retention/run-now", {"dry_run": False}, timeout=600)
    stats = answer.get("stats", answer) if isinstance(answer, dict) else {}
    until = str(stats.get("working_files_grace_until") or "")
    now = datetime.now(timezone.utc)
    waits = bool(until) and now + timedelta(days=29) < datetime.fromisoformat(until) <= now + timedelta(days=30, hours=1)
    check(waits is not broken, f"the sweep's grace ends {until or 'never'}")
    check(not stats.get("working_uploads_binned"), f"the sweep took {stats.get('working_uploads_binned')} upload(s)")
    for path in _old_file_paths(ctx):
        done = ctx.proxy_exec(f"test -f {shlex.quote(path)}", timeout=60)
        check(done.returncode == 0, f"the sweep removed {path}")
    return f"the window waits until {until}; nothing removed"


@scenario("after-trigger-key", layer="upgrade", needs=("upgrade-script", "old-trigger-key"), needs_rig=True)
def after_trigger_key(ctx, broken: bool = False):
    """A triggers key minted on the previous release still fires its trigger, and keeps
    the expiry that release gave it, none where it gave none. Broken: the expiry is
    expected to have changed."""
    old = ctx.state["old_trigger"]
    status, body = Key(ctx.base, old["key"]).call("POST", old["path"], {"source": "the old key, after the update"})
    check(status < 300, f"the previous release's key fired its trigger with {status}: {str(body)[:200]}")
    rows = ctx.owner.ok("GET", "/v1/user-api-keys").get("keys") or []
    row = next((r for r in rows if r.get("id") == old["id"]), None)
    check(row is not None, "the previous release's key is not in the owner's list")
    kept = row.get("expires_at") == old.get("expires_at")
    check(kept is not broken, f"the previous release's key expired at {old.get('expires_at')!r} and now at "
                              f"{row.get('expires_at')!r}")
    return f"the old key fires its trigger and still expires {old.get('expires_at') or 'never'}"


@scenario("after-no-host-waits", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_no_host_waits(ctx, broken: bool = False):
    """No tool's host waits for an admin's Allow after the update: the shipped tools'
    hosts are the allowlist's rows, and Admin, Security asks for nothing. Broken: a
    waiting host is expected."""
    listed = ctx.owner.ok("GET", "/v1/admin/oauth-bearer-allowlist")
    pending, entries = listed.get("pending") or [], listed.get("entries") or []
    check(bool(pending) is broken, f"hosts wait for an Allow after the update: {str(pending)[:300]}")
    check(entries, "the allowlist holds no row after the update")
    return f"{len(entries)} allowlist row(s), no host waits"


def _exit_claim_after(ctx, broken: bool, claim) -> str:
    """One of the credential exit's claims, as written, on the upgraded install: the
    exit has no switch since 2.0, so it holds there with no step by the admin."""
    return claim(ctx, broken=broken)


@scenario("after-exit-in-the-session", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_exit_in_the_session(ctx, broken: bool = False):
    """On the upgraded install a tool's key reaches a session as a placeholder, and the
    value is in no process, file or log line. Broken: the claim's own."""
    from claims import c30_exit
    return _exit_claim_after(ctx, broken, c30_exit.exit_no_value_in_the_session)


@scenario("after-exit-on-compute", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_exit_on_compute(ctx, broken: bool = False):
    """The same on the upgraded install's compute service. Broken: the claim's own."""
    from claims import c30_exit
    return _exit_claim_after(ctx, broken, c30_exit.exit_no_value_on_compute)


@scenario("after-exit-on-the-machine", layer="upgrade", needs=("upgrade-script", "after-machine"), needs_rig=True,
          machine=True)
def after_exit_on_the_machine(ctx, broken: bool = False):
    """The same on the machine paired under the previous release, once it updated
    itself. Broken: the claim's own."""
    from claims import c30_exit
    return _exit_claim_after(ctx, broken, c30_exit.exit_no_value_on_a_paired_machine)


@scenario("after-rolling-order", layer="upgrade", needs=("upgrade-script",), needs_rig=True)
def after_rolling_order(ctx):
    """An update from one 2.0 build to another waits for a running turn: it finishes whole,
    a card is asked again, a message sent during the wait goes out, and the new server
    holds nothing. The last of this layer: it replaces the install under the others."""
    ctx.require_rig()
    roll_to = _on_the_first_tag(ctx)
    before = _proxy_image(ctx)
    work = s55_continuity.open_work(ctx)
    candidate = Path(ctx.candidate_dir)
    shutil.copy(candidate / "scripts" / "upgrade.sh", ctx.install_dir / "upgrade.sh")
    log = ctx.run_dir / "upgrade-rolling.log"
    ran: list[subprocess.CompletedProcess] = []

    def update(mode: str = "w"):
        with log.open(mode) as out:
            ran.append(subprocess.run(
                ["bash", "upgrade.sh", "--to", roll_to, "--compose-dir", str(candidate)],
                cwd=ctx.install_dir, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                timeout=1500, check=False, env={**os.environ, "OTODOCK_UPGRADE_WAIT_S": str(HEALTH_WAIT_S)}))

    thread = threading.Thread(target=update)
    thread.start()
    try:
        ctx.owner.wait_until("the server holding new work", lambda: "holding" in ctx.admin("status").stdout,
                             timeout=240, every=2)
        s55_continuity.message_during_the_wait(work)
    finally:
        thread.join(timeout=1500)
        work.running.close()
        work.waiting.close()
    said = log.read_text()
    check(ran and ran[0].returncode == 0, f"upgrade.sh failed: {said[-500:]}")
    check(WAITS in said and SWAP in said and said.index(WAITS) < said.index(SWAP),
          f"the wait comes before the swap: {said[-500:]}")
    check(_proxy_image(ctx) != before, "the swap replaced nothing: this run proved no swap")
    http = Http(ctx.base)
    http_wait(ctx, lambda: http.call("GET", "/health", timeout=5)[0] == 200)
    s70_compute._signed_in(ctx)
    ctx.people.clear()
    s55_continuity.after_the_stop(ctx, work)
    status = ctx.admin("status")
    check(status.returncode == 0 and "holding" not in status.stdout, f"the new server still holds: {status.stdout!r}")
    # The script's own advice after a failure: the version it is on. Compose
    # recreates nothing, so the server that drained goes on running.
    swapped_in = _proxy_image(ctx)
    update("a")
    check(ran[-1].returncode == 0, f"upgrade.sh on the same version failed: {log.read_text()[-500:]}")
    check(_proxy_image(ctx) == swapped_in, "the same version replaced the image")
    status = ctx.admin("status")
    check(status.returncode == 0 and "holding" not in status.stdout, f"the same version ends holding: {status.stdout!r}")
    answer = "It answers."
    chat = ctx.owner.chat(ctx.agent, engine=s55_continuity.CLAUDE, model=s55_continuity.CLAUDE_MODEL,
                          text="A new chat. " + script({"text": answer}))
    try:
        chat.wait_done()
        check(answer in assistant_text(chat.rows()), f"a new chat after it: {assistant_text(chat.rows())[:200]!r}")
    finally:
        chat.close()
    return "the turn finished, the card came again, the message went out, nothing holds, also on the same version again"
