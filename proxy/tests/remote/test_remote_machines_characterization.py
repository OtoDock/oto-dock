"""Characterization of the remote machines routes over fixture machines: a
machine row as the list and the one-machine read answer it (its live status,
browser fields and CLI pins), each settings route's refusal on a compute
machine and on another person's machine, the policy frame a setting pushes to
a connected machine, the bootstrap script's header for each ``?os=`` and the
answers of "Update now". A module split moves these routes and their helpers
to other modules, and every answer here stays the same; a change of an answer
records its golden again, with the reason in the commit. The machines' live
side is a fake connection manager reached through
``core.remote.satellite_connection``; rows are real."""
import base64
import hashlib
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from api.remote import compute_machines, remote_machines as rm
from auth.providers import UserContext, get_current_user
from core import placement
from core.remote import satellite_connection, satellite_link
from services.remote import remote_status, tools_ahead
from storage import remote_store
from storage.agents import agent_store
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden
from ws import satellite as sat_ws

REPO = Path(__file__).resolve().parents[3]
AGENT = "char-rm"
LATEST = "9.9.9"
NOW = 1000.0  # the clock the live status and the machine links read (monotonic seconds)
_TARBALL = b"the fixed satellite tarball"
_LAST_SEEN = "2026-01-02T03:04:05+00:00"

ADMIN = UserContext(sub="user-admin", email="admin@test.com", name="Admin User", role="admin")
MEMBER = UserContext(sub="user-viewer", email="viewer@test.com", name="Viewer User", role="member")
OTHER_SUB = "user-viewer2"


class _Conn:
    """A machine's live connection: its version, its last contact on the
    fixed clock, its local link, and every frame enqueued to it."""

    def __init__(self, version: str, age_s: float, *, link_down_s: float | None = None) -> None:
        self.satellite_version = version
        self.capabilities: dict = {}
        self.last_heartbeat = self.last_frame_at = NOW - age_s
        self.last_seen_iso = ""
        self.tunnel_ok = link_down_s is None
        self.tunnel_down_since = None if link_down_s is None else NOW - link_down_s
        self.tunnel_error = "" if link_down_s is None else "connection refused"
        self.sent: list = []
        self.send_fails = False

    async def enqueue_send(self, msg, *, bulk: bool = False) -> None:
        if self.send_fails:
            raise ConnectionError("socket closed")
        self.sent.append(msg)


class _Manager:
    """The connection manager the routes reach: real link state, the
    connections this test made, and the session ceilings it was told."""

    def __init__(self) -> None:
        self.links = satellite_link.MachineLinks(self)
        self.conns: dict[str, _Conn] = {}
        self.ceilings: list = []

    def get_connection(self, machine_id: str):
        return self.conns.get(machine_id)

    def is_connected(self, machine_id: str) -> bool:
        return machine_id in self.conns

    def compute_machine_ids(self) -> list[str]:
        return []  # no compute machine is signed in

    def note_max_sessions(self, machine_id: str, value) -> None:
        self.ceilings.append([machine_id, value])

    def expect_update_ack(self, machine_id: str):
        """Every program at the floor acknowledges a push it read."""
        import asyncio
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(LATEST)
        return fut


def _machine(mid: str, name: str, scope: str, owner: str | None, **facts) -> dict:
    row = remote_store.create_remote_machine(machine_id=mid, name=name, registered_by=owner, pairing_scope=scope)
    if "version" in facts:
        remote_store.set_satellite_version(mid, facts["version"])
    if "last_seen" in facts:
        remote_store.update_machine_status(mid, "offline", last_seen=facts["last_seen"])
    if "capabilities" in facts:
        remote_store.update_machine_capabilities(mid, facts["capabilities"])
    if facts.get("paused"):
        remote_store.set_paused(mid, True)
    return row


@pytest.fixture
def world(temp_db, monkeypatch):
    """Five machines (a compute machine, another person's laptop, the
    caller's own machine, and two platform machines online), a client whose
    caller the test sets, and what the doors were told."""
    told: list = []
    cm = _Manager()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(remote_status, "time", SimpleNamespace(monotonic=lambda: NOW))
    # An update's mark ends when its connection spoke after it: the send is
    # stamped on the clock a connection's last frame is.
    monkeypatch.setattr(satellite_link, "time", SimpleNamespace(monotonic=lambda: NOW))
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", LATEST)

    async def _broadcast(machine_id, machine, from_version, to_version):
        told.append(["broadcast_updating", machine_id, from_version, to_version])

    monkeypatch.setattr(sat_ws, "_broadcast_satellite_updating", _broadcast)
    monkeypatch.setattr(tools_ahead, "after_assignment", lambda mid: told.append(["tools_ahead_assignment", mid]))
    monkeypatch.setattr(config, "PINNED_CLAUDE_CODE_VERSION", "1.2.3")
    monkeypatch.setattr(config, "PINNED_CODEX_VERSION", "4.5.6")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://otodock.example.test")
    # The tarball every script and push carries, its hash fixed with it (the
    # cache is the one object the build reads, mutated in place).
    for key, value in (("bytes", _TARBALL), ("built_at", float("inf")),
                       ("sha256", hashlib.sha256(_TARBALL).hexdigest())):
        monkeypatch.setitem(rm._TARBALL_CACHE, key, value)

    # The agent's row; its folder's history (the created hook's git work) is
    # no part of these answers.
    monkeypatch.setattr(agent_store, "_created_hooks", [])
    agent_store.create_agent(AGENT, "Char Remote")
    _machine("m-compute", "Compute", placement.PAIRING_COMPUTE, None)
    _machine("m-laptop", "Laptop", placement.PAIRING_USER, OTHER_SUB, version="0.9.0", last_seen=_LAST_SEEN)
    _machine("m-mine", "Mine", placement.PAIRING_USER, MEMBER.sub, last_seen=_LAST_SEEN, paused=True)
    _machine("m-rack", "Rack", placement.PAIRING_ADMIN, ADMIN.sub, version="0.9.0", last_seen=_LAST_SEEN,
             capabilities={"os": "linux", "cli_status": {"claude": "1.2.0"}, "max_sessions": 4})
    _machine("m-shelf", "Shelf", placement.PAIRING_ADMIN, ADMIN.sub, version=LATEST,
             capabilities={"os": "windows", "insecure_transport": False})
    remote_store.set_allow_full_fs("m-rack", True)
    remote_store.set_device_grants("m-rack", ["computer", "browser"])
    remote_store.set_browser_mode("m-rack", "own")
    remote_store.set_browser_extension_token("m-rack", "abcdefghijklmnop0123456789")
    remote_store.set_browser_unattended("m-rack", True)
    remote_store.set_browser_profile("m-rack", "Work")
    remote_store.set_agent_remote_target(agent_slug=AGENT, machine_id="m-rack", added_by=ADMIN.sub)
    cm.conns["m-rack"] = _Conn("0.9.0", 30.0)
    cm.conns["m-shelf"] = _Conn(LATEST, 75.0, link_down_s=12.0)

    caller = {"user": ADMIN}
    app = FastAPI()
    app.include_router(rm.router)
    app.add_exception_handler(remote_store.ComputeMachineRefused,  # type: ignore[arg-type]
                              compute_machines.compute_machine_refused)  # as app.py registers it
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    client = TestClient(app)

    def call(method: str, path: str, user: UserContext = ADMIN, **kw):
        caller["user"] = user
        return client.request(method, path, **kw)

    told.clear()
    yield SimpleNamespace(call=call, told=told, cm=cm)
    for mid in ("m-rack", "m-shelf", "m-laptop", "m-mine", "m-flaky"):
        sat_ws._pending_pushed_updates.pop(mid, None)


def _answer(resp) -> dict:
    return {"status": resp.status_code, "body": resp.json()}


def _refusal(resp) -> list:
    """A refusal as its status and sentence; an answer as its status and body."""
    body = resp.json()
    return [resp.status_code, body.get("detail", body) if isinstance(body, dict) else body]


def _row(machine: dict) -> dict:
    return {**machine, "created_at": "<created_at>"} if machine.get("created_at") else machine


def _stored(mid: str, *columns: str) -> dict:
    with get_conn() as conn:
        row = conn.execute(f"SELECT {', '.join(columns)} FROM remote_machines WHERE id = %s", (mid,)).fetchone()
    return dict(row)


# ── a machine row ────────────────────────────────────────────────────────────


def test_the_machine_list(world):
    resp = world.call("GET", "/v1/admin/remote-machines")
    body = resp.json()
    check_golden("remote-machines/list", {
        "status": resp.status_code,
        "machines": [_row(m) for m in body["machines"]],
        "keys": sorted(body),
        "member": _refusal(world.call("GET", "/v1/admin/remote-machines", MEMBER)),
    })


def test_one_machine(world):
    got = {}
    for mid in ("m-rack", "m-shelf", "m-laptop", "m-compute"):
        resp = world.call("GET", f"/v1/admin/remote-machines/{mid}")
        got[mid] = {"status": resp.status_code, "body": _row(resp.json())}
    got["unknown"] = _refusal(world.call("GET", "/v1/admin/remote-machines/m-nobody"))
    got["member"] = _refusal(world.call("GET", "/v1/admin/remote-machines/m-rack", MEMBER))
    check_golden("remote-machines/one-machine", got)


# ── the settings routes' refusals ────────────────────────────────────────────

_ADMIN_ROUTES = [
    ("PUT", "auto-update", {"enabled": False}),
    ("PUT", "allow-full-fs", {"enabled": True}),
    ("PUT", "all-roles", {"enabled": True}),
    ("PUT", "max-sessions", {"max_sessions": 3}),
    ("PUT", "device-grants", {"grants": ["browser"]}),
    ("PUT", "browser-profile", {"profile": "Work"}),
    ("PUT", "browser-mode", {"mode": "own"}),
    ("PUT", "browser-token", {"token": "abcdefghijklmnop1234"}),
    ("DELETE", "browser-token", None),
    ("PUT", "browser-unattended", {"enabled": True}),
]
_USER_ROUTES = [
    ("PUT", "auto-update", {"enabled": False}),
    ("PUT", "allow-full-fs", {"enabled": True}),
    ("PUT", "device-grants", {"grants": ["browser"]}),
    ("PUT", "browser-profile", {"profile": "Work"}),
    ("PUT", "browser-unattended", {"enabled": True}),
    ("PUT", "browser-mode", {"mode": "own"}),
    ("PUT", "browser-token", {"token": "abcdefghijklmnop1234"}),
    ("DELETE", "browser-token", None),
]


def _settings(world, base: str, routes: list, targets: dict) -> dict:
    out: dict = {}
    for method, setting, body in routes:
        row = out[f"{method} {setting}"] = {}
        for label, (mid, user) in targets.items():
            kw = {} if body is None else {"json": body}
            row[label] = _refusal(world.call(method, f"{base}/{mid}/{setting}", user, **kw))
    return out


def test_the_admin_settings_refusals(world):
    got = _settings(world, "/v1/admin/remote-machines", _ADMIN_ROUTES, {
        "compute": ("m-compute", ADMIN),
        "another_persons": ("m-laptop", ADMIN),
        "a_member_calling": ("m-rack", MEMBER),
        "unknown": ("m-nobody", ADMIN),
    })
    got["another_persons_after"] = _stored("m-laptop", "auto_update_enabled", "allow_full_fs", "max_sessions",
                                           "device_grants", "browser_mode", "all_roles_run_here")
    got["told"] = world.told
    got["ceilings"] = world.cm.ceilings
    check_golden("remote-machines/admin-settings-refusals", got)


def test_the_owner_settings_refusals(world):
    got = _settings(world, "/v1/users/me/remote-machines", _USER_ROUTES, {
        "compute": ("m-compute", MEMBER),
        "another_persons": ("m-laptop", MEMBER),
        "a_platform_machine": ("m-rack", MEMBER),
        "unknown": ("m-nobody", MEMBER),
    })
    got["told"] = world.told
    check_golden("remote-machines/owner-settings-refusals", got)


def _browser_steps(world, base: str, user: UserContext) -> dict:
    """The browser settings in the order a person meets their refusals:
    before the grant, before ``own``, then each value checked and stored."""
    steps = [
        ("mode_unknown", "PUT", "browser-mode", {"mode": "borrowed"}),
        ("mode_own_without_grant", "PUT", "browser-mode", {"mode": "own"}),
        ("token_before_own", "PUT", "browser-token", {"token": "abcdefghijklmnop1234"}),
        ("unattended_before_own", "PUT", "browser-unattended", {"enabled": True}),
        ("profile_before_own", "PUT", "browser-profile", {"profile": "Work"}),
        ("profile_cleared_before_own", "PUT", "browser-profile", {"profile": "  "}),
        ("unattended_off_before_own", "PUT", "browser-unattended", {"enabled": False}),
        ("grant_browser", "PUT", "device-grants", {"grants": ["browser"]}),
        ("mode_own", "PUT", "browser-mode", {"mode": "own"}),
        ("token_junk", "PUT", "browser-token", {"token": "short"}),
        ("token_pasted_line", "PUT", "browser-token",
         {"token": " 'PLAYWRIGHT_MCP_EXTENSION_TOKEN=\"abcdefghijklmnop0123_-xyz\"' "}),
        ("unattended_on", "PUT", "browser-unattended", {"enabled": True}),
        ("profile_two_lines", "PUT", "browser-profile", {"profile": "Work\nHome"}),
        ("profile_too_long", "PUT", "browser-profile", {"profile": "p" * 200}),
        ("profile", "PUT", "browser-profile", {"profile": "  Work  "}),
        ("mode_dedicated_keeps_token", "PUT", "browser-mode", {"mode": "dedicated"}),
        ("token_cleared", "DELETE", "browser-token", None),
    ]
    out = {}
    for label, method, setting, body in steps:
        kw = {} if body is None else {"json": body}
        out[label] = _refusal(world.call(method, f"{base}/{setting}", user, **kw))
    return out


def test_the_browser_settings_of_a_platform_machine(world):
    got = _browser_steps(world, "/v1/admin/remote-machines/m-shelf", ADMIN)
    row = world.call("GET", "/v1/admin/remote-machines/m-shelf").json()
    got["row_after"] = {k: row[k] for k in ("browser_mode", "browser_extension_token_set", "browser_unattended",
                                             "browser_profile", "device_grants")}
    got["frames"] = world.cm.conns["m-shelf"].sent
    check_golden("remote-machines/browser-platform-machine", got)


def test_the_browser_settings_of_ones_own_machine(world):
    got = _browser_steps(world, "/v1/users/me/remote-machines/m-mine", MEMBER)
    row = world.call("GET", "/v1/admin/remote-machines/m-mine").json()
    got["row_after"] = {k: row[k] for k in ("browser_mode", "browser_extension_token_set", "browser_unattended",
                                             "browser_profile", "device_grants")}
    check_golden("remote-machines/browser-own-machine", got)


def test_a_platform_machines_other_settings(world):
    base = "/v1/admin/remote-machines/m-rack"
    got = {
        "all_roles_on": _refusal(world.call("PUT", f"{base}/all-roles", json={"enabled": True})),
        "max_sessions_cleared": _refusal(world.call("PUT", f"{base}/max-sessions", json={"max_sessions": None})),
        "auto_update_off": _refusal(world.call("PUT", f"{base}/auto-update", json={"enabled": False})),
        "owner_auto_update_as_admin": _refusal(world.call(
            "PUT", "/v1/users/me/remote-machines/m-laptop/auto-update", json={"enabled": False})),
        "owner_auto_update_own": _refusal(world.call(
            "PUT", "/v1/users/me/remote-machines/m-mine/auto-update", MEMBER, json={"enabled": False})),
    }
    got["stored"] = {mid: _stored(mid, "all_roles_run_here", "max_sessions", "auto_update_enabled")
                     for mid in ("m-rack", "m-laptop", "m-mine")}
    got["ceilings"] = world.cm.ceilings
    got["frames"] = world.cm.conns["m-rack"].sent
    check_golden("remote-machines/platform-machine-settings", got)


# ── the policy a setting pushes ──────────────────────────────────────────────


def test_the_policy_update_frame(world):
    world.cm.conns["m-mine"] = mine = _Conn("0.9.0", 5.0)
    rack = world.cm.conns["m-rack"]
    admin = "/v1/admin/remote-machines/m-rack"
    owner = "/v1/users/me/remote-machines/m-mine"
    got = {
        "admin_allow_full_fs": _answer(world.call("PUT", f"{admin}/allow-full-fs", json={"enabled": False})),
        "admin_device_grants": _answer(world.call("PUT", f"{admin}/device-grants",
                                                  json={"grants": ["computer", "app", "computer"]})),
        "admin_bad_grant": _refusal(world.call("PUT", f"{admin}/device-grants", json={"grants": ["camera"]})),
        "admin_max_sessions": _answer(world.call("PUT", f"{admin}/max-sessions", json={"max_sessions": 2})),
        "admin_max_sessions_zero": _refusal(world.call("PUT", f"{admin}/max-sessions", json={"max_sessions": 0})),
        "owner_allow_full_fs": _answer(world.call("PUT", f"{owner}/allow-full-fs", MEMBER, json={"enabled": True})),
        "owner_device_grants": _answer(world.call("PUT", f"{owner}/device-grants", MEMBER,
                                                  json={"grants": ["browser"]})),
        "offline_machine": _answer(world.call("PUT", "/v1/admin/remote-machines/m-laptop/allow-full-fs",
                                              json={"enabled": True})),
    }
    got["frames"] = {"m-rack": rack.sent, "m-mine": mine.sent}
    got["told"] = world.told
    got["ceilings"] = world.cm.ceilings
    check_golden("remote-machines/policy-update", got)


# ── the bootstrap script ─────────────────────────────────────────────────────

_PAYLOAD = re.compile(r"(BASELINE_TOOLS_B64|CREDENTIAL_HELPER_B64)( = '|=\")([A-Za-z0-9+/=]*)")
_SECRET = re.compile(r"(MACHINE_SECRET(?: = '|=\"))([^'\"]+)")


def _named_payload(match: re.Match) -> str:
    """A payload of the repository's own scripts, named by its file."""
    data = base64.b64decode(match.group(3))
    for name in ("install-baseline-tools.sh", "install-baseline-tools.ps1", "oto-git-credential-helper"):
        if data and data == (REPO / "scripts" / name).read_bytes():
            return f"{match.group(1)}{match.group(2)}<scripts/{name}>"
    return f"{match.group(1)}{match.group(2)}<{len(data)} other bytes>"


def test_the_bootstrap_script_header(world):
    got: dict = {}
    for word, template in (("linux", "install.sh"), ("macos", "install.sh"), ("windows", "install.ps1")):
        token = remote_store.create_remote_machine(
            machine_id=f"m-boot-{word}", name=f"Boot {word}", registered_by=ADMIN.sub)["pairing_token"]
        resp = world.call("GET", f"/v1/satellite/bootstrap?os={word}", headers={"X-Pairing-Token": token})
        text = resp.text
        marker = text.index("template body ---\n") + len("template body ---\n")
        body = (REPO / "satellite" / template).read_text()
        got[word] = {
            "status": resp.status_code,
            "media_type": resp.headers["content-type"],
            "cache_control": resp.headers["cache-control"],
            "header": _SECRET.sub(r"\1<machine-secret>", _PAYLOAD.sub(_named_payload, text[:marker])).split("\n"),
            "template_follows": text[marker:] == (body.split("\n", 1)[1] if body.startswith("#!") else body),
            "token_spent": _refusal(world.call("GET", f"/v1/satellite/bootstrap?os={word}",
                                               headers={"X-Pairing-Token": token})),
        }
    got["unknown_os"] = _refusal(world.call("GET", "/v1/satellite/bootstrap?os=Plan9",
                                            headers={"X-Pairing-Token": "whatever"}))
    got["no_token"] = _refusal(world.call("GET", "/v1/satellite/bootstrap?os=linux"))
    got["bad_token"] = _refusal(world.call("GET", "/v1/satellite/bootstrap",
                                           headers={"X-Pairing-Token": "not-a-token"}))
    check_golden("remote-machines/bootstrap", got)


# ── update now ───────────────────────────────────────────────────────────────


def test_update_now(world):
    admin = "/v1/admin/remote-machines/{}/update-now"
    owner = "/v1/users/me/remote-machines/{}/update-now"
    rack = world.cm.conns["m-rack"]
    _machine("m-plain", "Plain", placement.PAIRING_ADMIN, ADMIN.sub, version="0.9.0",
             capabilities={"insecure_transport": True})
    _machine("m-flaky", "Flaky", placement.PAIRING_ADMIN, ADMIN.sub, version="0.9.0")
    world.cm.conns["m-flaky"] = flaky = _Conn("0.9.0", 10.0)
    flaky.send_fails = True
    got = {
        "pushed_now": _answer(world.call("POST", admin.format("m-rack"))),
        "plaintext_link": _refusal(world.call("POST", admin.format("m-plain"))),
        "send_fails": _refusal(world.call("POST", admin.format("m-flaky"))),
        "pushed_again": _refusal(world.call("POST", admin.format("m-rack"))),
        "newest_version": _refusal(world.call("POST", admin.format("m-shelf"))),
        "queued": _answer(world.call("POST", admin.format("m-laptop"))),
        "queued_again": _refusal(world.call("POST", admin.format("m-laptop"))),
        "compute": _refusal(world.call("POST", admin.format("m-compute"))),
        "unknown": _refusal(world.call("POST", admin.format("m-nobody"))),
        "member_on_admin_route": _refusal(world.call("POST", admin.format("m-mine"), MEMBER)),
        "owner_queued": _answer(world.call("POST", owner.format("m-mine"), MEMBER)),
        "owner_on_another_persons": _refusal(world.call("POST", owner.format("m-laptop"), MEMBER)),
    }
    got["frames"] = [{**f, "tarball_b64": base64.b64decode(f["tarball_b64"]).decode()} for f in rack.sent]
    got["told"] = world.told
    got["update_running"] = {mid: world.cm.links.update_running(mid) for mid in ("m-rack", "m-laptop", "m-flaky")}
    got["pushed_targets"] = {mid: sat_ws._pending_pushed_updates.get(mid) for mid in ("m-rack", "m-laptop", "m-flaky")}
    got["pending_update"] = {mid: _stored(mid, "pending_update")["pending_update"]
                             for mid in ("m-rack", "m-laptop", "m-mine", "m-shelf", "m-plain", "m-flaky")}
    got["listed_update_state"] = {m["id"]: m["update_state"]
                                  for m in world.call("GET", "/v1/admin/remote-machines").json()["machines"]}
    check_golden("remote-machines/update-now", got)
