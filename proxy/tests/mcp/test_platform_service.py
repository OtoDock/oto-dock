"""The platform's own containers that are no tool (``services/containers/
platform_service.py``): the render browser found by Docker's labels, started
by the door when its health does not answer, held for the whole of a render
job, stopped by the idle sweep only when it runs with no job, and a start that
fails answered as no renderer.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

from services.containers import door, idle, lifecycle, platform_service, state
from services.containers.door import service_answers as _real_answers
from services.containers.platform_service import (
    RENDER,
    container_of as _real_container_of,
    prepare_on_bare_metal as _real_prepare,
)

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    door.reset_for_tests()
    idle.reset_for_tests()
    state.reset_for_tests()
    platform_service.reset_for_tests()
    yield
    state.reset_for_tests()
    platform_service.reset_for_tests()


class FakeDocker:
    """``docker`` as the platform service asks it: the containers by their
    labels, and their runs."""

    def __init__(self, containers: dict[str, dict]):
        self.containers = containers
        self.calls: list[list[str]] = []

    def __call__(self, *args: str, timeout: float = 30):
        self.calls.append(list(args))
        out, rc = "", 0
        if args[0] == "ps":
            filters = dict(a.split("=", 1)[1].split("=", 1) for a in args if a.startswith("label="))
            out = "\n".join(cid for cid, c in self.containers.items()
                            if all(c["labels"].get(k) == v for k, v in filters.items()))
        elif args[:2] == ("container", "inspect"):
            # The proxy's own container, read as through the socket proxy.
            c = self.containers.get(args[-1])
            out, rc = ((json.dumps({"id": args[-1], "hostname": c.get("hostname", args[-1]),
                                    "labels": c["labels"]}), 0) if c else ("", 1))
        elif args[0] == "inspect":
            out = "true" if self.containers[args[-1]]["running"] else "false"
        elif args[0] == "wait":
            if self.containers[args[1]]["running"] and not self.containers[args[1]].get("exits"):
                raise subprocess.TimeoutExpired(args, timeout)
            self.containers[args[1]]["running"] = False
        elif args[0] == "start":
            self.containers[args[1]]["running"] = True
        elif args[0] == "stop":
            self.containers[args[-1]]["running"] = False
        return subprocess.CompletedProcess(["docker", *args], rc, out, "")


def _labels(project: str, service: str = "render-browser") -> dict:
    return {"com.docker.compose.project": project, "com.docker.compose.service": service}


def test_its_container_is_the_one_of_its_stack_and_service_and_two_are_refused(monkeypatch):
    """Found by its compose project and service, never by a name: a second
    stack's container on the same Docker is never touched, and two of its
    own are refused."""
    from core.config import deployment
    monkeypatch.setattr(platform_service, "container_of", _real_container_of)
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(platform_service.socket, "gethostname", lambda: "proxy1")
    fake = FakeDocker({
        "proxy1": {"labels": _labels("otodock", "otodock-proxy"), "running": True},
        "rb-ours": {"labels": _labels("otodock"), "running": False},
        "rb-theirs": {"labels": _labels("otodock-second"), "running": False},
        "other": {"labels": _labels("otodock", "file-tools"), "running": True},
    })
    monkeypatch.setattr(platform_service, "_docker", fake)
    assert platform_service.container_of(RENDER) == ("rb-ours", "")
    fake.containers["rb-twin"] = {"labels": _labels("otodock"), "running": False}
    cid, why = platform_service.container_of(RENDER)
    assert cid == "" and "more than one" in why
    # A bare-metal install's project is the folder's own.
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    import config
    assert platform_service.project(RENDER) == f"otodock-{config.INSTALL_ID}-render-browser".lower()


def test_a_stack_whose_own_project_cannot_be_read_finds_no_container(monkeypatch):
    from core.config import deployment
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(platform_service, "container_of", _real_container_of)
    monkeypatch.setattr(platform_service.socket, "gethostname", lambda: "unknown")
    monkeypatch.setattr(platform_service, "_docker", FakeDocker({}))
    cid, why = platform_service.container_of(RENDER)
    assert cid == "" and "cannot be read" in why


def _answers_after_start(monkeypatch, fake: FakeDocker, cid: str):
    async def answers(svc) -> bool:
        return fake.containers[cid]["running"] and fake.containers[cid].get("fresh", False)
    monkeypatch.setattr(door, "service_answers", answers)
    real_start = fake.__call__

    def docker(*args, timeout: float = 30):
        r = real_start(*args, timeout=timeout)
        if args[0] == "start":
            fake.containers[cid]["fresh"] = True
        return r
    monkeypatch.setattr(platform_service, "_docker", docker)


def test_a_stopped_container_is_started_by_the_health_read_even_when_marked_awake(monkeypatch):
    """No asleep mark decides: the health that does not answer does. With
    the idle sweep off (minutes 0) a job still starts it."""
    import config
    monkeypatch.setattr(config, "OTODOCK_TOOLS_IDLE_MINUTES", 0)
    monkeypatch.setattr(platform_service, "container_of", lambda svc: ("rb", ""))
    fake = FakeDocker({"rb": {"labels": {}, "running": False}})
    _answers_after_start(monkeypatch, fake, "rb")
    assert state.of(RENDER.name).asleep is False
    assert asyncio.run(door.ready(RENDER)) == ""
    assert ["start", "rb"] in fake.calls
    st = state.of(RENDER.name)
    assert st.asleep is False and st.failed == "" and not st.waking


def test_a_start_waits_for_the_last_run_and_stops_one_that_does_not_end(monkeypatch):
    monkeypatch.setattr(platform_service, "container_of", lambda svc: ("rb", ""))
    monkeypatch.setattr(door, "SERVICE_EXIT_WAIT_S", 0.1)
    fake = FakeDocker({"rb": {"labels": {}, "running": True, "exits": True}})
    _answers_after_start(monkeypatch, fake, "rb")
    assert asyncio.run(door.ready(RENDER)) == ""
    assert [c[0] for c in fake.calls] == ["inspect", "wait", "start"]
    fake2 = FakeDocker({"rb": {"labels": {}, "running": True}})
    _answers_after_start(monkeypatch, fake2, "rb")
    fake2.containers["rb"]["fresh"] = False
    assert asyncio.run(door.ready(RENDER)) == ""
    assert [c[0] for c in fake2.calls] == ["inspect", "wait", "stop", "start"]


def test_a_failed_start_answers_no_renderer_and_is_kept_a_minute(monkeypatch):
    from services.apps import app_render
    calls: list[str] = []

    def wake(svc, budget_s):
        calls.append(svc.name)
        state.failed_start(svc.name, "no container of render-browser in the project otodock")
        return False
    monkeypatch.setattr(lifecycle, "wake_service", wake)
    ok, reason = asyncio.run(app_render.renderer_available())
    assert (ok, reason) == (False, "the render browser could not start")
    assert state.of(RENDER.name).failed == state.FAILED
    # The no is kept: the next check tries no start.
    assert asyncio.run(app_render.renderer_available()) == (False, "the render browser could not start")
    assert calls == ["render-browser"]


def test_a_render_job_holds_the_render_browser_from_its_start_to_its_end(monkeypatch, tmp_path):
    """The hold is taken before the browser is made to answer and given back
    after the job: the sweep never stops it under a job, and every call goes
    to the render browser with a token of its own."""
    from auth import render_principal as rp
    from services.apps import app_render, app_supervisor, releases
    held: list[tuple[str, bool]] = []

    async def available():
        held.append(("ready", state.in_use(RENDER.name)))
        return True, ""

    async def call(base, token, path, *, timeout_s):
        held.append(("call", state.in_use(RENDER.name)))
        held.append((base, bool(rp.verify(token))))
        return {"ready": True, "pages": []}

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(app_render, "renderer_available", available)
    monkeypatch.setattr(app_render, "_call_renderer", call)
    monkeypatch.setattr(app_supervisor, "start", nothing)
    monkeypatch.setattr(app_supervisor, "stop", nothing)
    monkeypatch.setattr(releases, "tree_sha", lambda d: "a" * 64)
    monkeypatch.setattr(releases, "scratch_data_dir", lambda row: tmp_path / "scratch")
    monkeypatch.setattr(releases, "remove_tree", lambda d: None)
    monkeypatch.setattr(app_render, "_keep", lambda row, report: None)
    row = {"id": "0b1e7c1a-2f3d-4e5f-8a9b-0c1d2e3f4a5b", "agent": "a", "slug": "s"}
    report = asyncio.run(app_render.render_tree(row, tmp_path, approved=True, seed=False))
    assert report.status == "ok"
    assert held == [("ready", True), ("call", True), (app_render.renderer_base_url(), True)]
    assert app_render.renderer_base_url() == platform_service.base_url(RENDER)
    assert not state.in_use(RENDER.name)


def test_the_sweep_stops_a_run_with_no_job_and_never_a_held_one(monkeypatch):
    import config
    monkeypatch.setattr(config, "OTODOCK_TOOLS_IDLE_MINUTES", 15)
    monkeypatch.setattr(idle, "_enabled_tools", lambda: [])
    monkeypatch.setattr(idle, "_reconcile", lambda manifests: None)
    monkeypatch.setattr(idle, "_direct_dials", lambda manifests: {})
    monkeypatch.setattr(platform_service, "container_of", lambda svc: ("rb", ""))
    fake = FakeDocker({"rb": {"labels": {}, "running": True}})
    monkeypatch.setattr(platform_service, "_docker", fake)
    st = state.of(RENDER.name)
    st.last_use = time.monotonic() - 16 * 60
    with door.hold(RENDER):
        assert asyncio.run(idle.sweep_once()) == []
    st.last_use = time.monotonic() - 16 * 60
    assert asyncio.run(idle.sweep_once()) == ["render-browser"]
    assert fake.containers["rb"]["running"] is False and st.asleep is True
    # Idle minutes 0: nothing is stopped, the exit after each job holds.
    fake.containers["rb"]["running"] = True
    monkeypatch.setattr(config, "OTODOCK_TOOLS_IDLE_MINUTES", 0)
    assert asyncio.run(idle.sweep_once()) == []


def test_the_health_read_takes_a_spent_run_as_no_answer(monkeypatch):
    import httpx
    bodies = {"/health": (503, {"status": "spent", "wall": True})}

    def handler(request: httpx.Request) -> httpx.Response:
        code, body = bodies[request.url.path]
        return httpx.Response(code, json=body)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(door, "service_answers", _real_answers)
    assert asyncio.run(door.service_answers(RENDER)) is False
    bodies["/health"] = (200, {"status": "spent", "wall": True})
    assert asyncio.run(door.service_answers(RENDER)) is False
    bodies["/health"] = (200, {"status": "ok", "wall": False})
    assert asyncio.run(door.service_answers(RENDER)) is False
    bodies["/health"] = (200, {"status": "ok", "wall": True, "render": True})
    assert asyncio.run(door.service_answers(RENDER)) is True


def test_its_port_and_name_are_no_tool_s():
    from services.mcp import compose_rewrite
    assert "render-browser" in compose_rewrite._PLATFORM_SERVICES
    assert compose_rewrite._is_reserved_name("render-browser")
    for manifest in (REPO / "mcps" / "custom").glob("*/manifest.json"):
        server = (json.loads(manifest.read_text()) or {}).get("server") or {}
        assert int(server.get("port") or 0) != RENDER.port, manifest
    compose = (REPO / "render-browser" / "docker-compose.yml").read_text()
    assert f"127.0.0.1:{RENDER.port}:{RENDER.port}" in compose


def test_a_bare_metal_start_builds_the_image_only_when_its_folder_changed(monkeypatch, tmp_path):
    """The folder's image is built from its sources by the tools' rule
    (``docker_manager._build_up``'s hash): a current one is only made,
    never rebuilt, and a build is recorded once it worked."""
    from services.mcp import docker_manager
    runs: list[list[str]] = []
    recorded: list[str] = []
    current = {"yes": False}
    monkeypatch.setattr(docker_manager, "_build_state", lambda subject: ("hash", ["otodock-render:local"]))
    monkeypatch.setattr(docker_manager, "_build_is_current", lambda subject, st: current["yes"])
    monkeypatch.setattr(docker_manager, "_run_up", lambda subject, args, timeout: runs.append(args) or (0, ""))
    monkeypatch.setattr(docker_manager, "_record_build", lambda subject, st: recorded.append(st[0]))
    folder = platform_service.Folder("render-browser", tmp_path, None, "otodock-x-render-browser")
    assert docker_manager._project_name(folder) == "otodock-x-render-browser"
    assert docker_manager.build_folder(folder, ["up", "--no-start"])
    assert runs[-1] == ["up", "--no-start", "--build"] and recorded == ["hash"]
    current["yes"] = True
    assert docker_manager.build_folder(folder, ["up", "--no-start"])
    assert runs[-1] == ["up", "--no-start", "--no-build"] and recorded == ["hash"]
    monkeypatch.setattr(docker_manager, "_run_up", lambda subject, args, timeout: (1, "no network"))
    assert docker_manager.build_folder(folder, ["up", "--no-start"]) is False


def test_the_bare_metal_start_runs_only_on_bare_metal_and_marks_a_failed_build(monkeypatch):
    from core.config import deployment
    from services.mcp import compose_rewrite, docker_manager
    built: list[str] = []
    monkeypatch.setattr(compose_rewrite, "ensure_t1_project_override", lambda project, service, path: None)
    monkeypatch.setattr(docker_manager, "build_folder", lambda folder, args: built.append(folder.name) or False)
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    _real_prepare()
    assert built == []
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    _real_prepare()
    assert built == ["render-browser"] and state.of(RENDER.name).failed == state.FAILED
    folder = platform_service.folder_of(RENDER)
    assert folder is not None and folder.mcp_dir == REPO / "render-browser"


def test_the_folder_s_network_takes_a_subnet_of_the_tools_pool(monkeypatch, tmp_path):
    import yaml

    import config
    from core.config import deployment
    from services.mcp import compose_rewrite
    monkeypatch.setattr(deployment, "current_mode", lambda: deployment.MANAGED_LOCAL)
    monkeypatch.setattr(config, "OTODOCK_MCP_ADDRESS_POOL", "10.201.0.0/16")
    monkeypatch.setattr(compose_rewrite, "_collect_used_subnets", lambda exclude_network="": ["10.201.0.0/24"])
    monkeypatch.setattr(compose_rewrite, "_picked_subnets", {})
    path = tmp_path / "docker-compose.override.yml"
    assert compose_rewrite.ensure_t1_project_override("otodock-x-render-browser", "render-browser", path) == path
    doc = yaml.safe_load(path.read_text())
    assert doc["networks"] == {"default": {"ipam": {"config": [{"subnet": "10.201.1.0/24"}]}}}
    # The pick is kept at the next start.
    monkeypatch.setattr(compose_rewrite, "_picked_subnets", {})
    compose_rewrite.ensure_t1_project_override("otodock-x-render-browser", "render-browser", path)
    assert yaml.safe_load(path.read_text()) == doc


def _told(monkeypatch, tmp_path, port: int) -> str:
    """The proxy's address the bare-metal override tells the render browser,
    the proxy running on ``port`` with ``PROXY_URL`` set in its own
    environment as the phone's README sets it."""
    import yaml

    import config
    from core.config import deployment
    from services.mcp import compose_rewrite
    monkeypatch.setattr(deployment, "current_mode", lambda: deployment.MANAGED_LOCAL)
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    monkeypatch.setattr(config, "PORT", port)
    monkeypatch.setenv("PROXY_URL", "http://127.0.0.1:8400")
    monkeypatch.setattr(compose_rewrite, "_pin_subnet", lambda project, recorded: None)
    path = tmp_path / "docker-compose.override.yml"
    assert compose_rewrite.ensure_t1_project_override("otodock-x-render-browser", RENDER.service, path) == path
    doc = yaml.safe_load(path.read_text())
    assert "networks" not in doc
    return doc["services"][RENDER.service]["environment"]["PROXY_URL"]


def test_the_render_browser_is_told_the_tools_address_never_the_proxy_s_own_proxy_url(monkeypatch, tmp_path):
    """A bare-metal install whose ``config.env`` sets ``PROXY_URL`` (the
    phone's ``http://127.0.0.1:8400``, which inside the container is the
    container itself): the render browser is told what the file tools are
    told, with no free subnet too, and its own compose file reads no
    ``PROXY_URL`` of the proxy's environment."""
    import yaml

    from services.mcp import mcp_registry, mcp_templating
    told = _told(monkeypatch, tmp_path, 8400)
    mcp_registry.scan_manifests()
    tools = mcp_templating._resolve_template("${platform.proxy_url_for_docker}",
                                             mcp_registry.get_manifest("file-tools"), "a")
    assert told == tools == "http://host.docker.internal:8400"
    base = (REPO / "render-browser" / "docker-compose.yml").read_text()
    assert "${PROXY_URL" not in base
    assert "PROXY_URL" not in (yaml.safe_load(base)["services"][RENDER.service].get("environment") or {})


def test_the_render_browser_is_told_the_proxy_s_own_port(monkeypatch, tmp_path):
    """A proxy on another port than 8400 (``dev-setup.sh``'s ``PROXY_PORT``)."""
    assert _told(monkeypatch, tmp_path, 8411) == "http://host.docker.internal:8411"


def test_a_start_with_no_room_on_the_host_says_so_and_starts_nothing(monkeypatch):
    """A platform dial's start asks the host's free memory first: refused,
    the reason a render reads, no start, no failure kept."""
    from core import concurrency
    from core.concurrency_scan import Admission
    asked: list = []

    async def admit(name, est_mb):
        asked.append((name, est_mb))
        return Admission(False, "tool_memory", "no room")

    async def silent(svc):
        return False
    monkeypatch.setattr(concurrency, "admit_wake", admit)
    monkeypatch.setattr(door, "service_answers", silent)
    monkeypatch.setattr(lifecycle, "wake_service", lambda svc, budget: pytest.fail("started with no room"))
    assert asyncio.run(door.ready(RENDER)) == (
        "there is not enough free memory to start the render browser right now")
    assert asked == [("render-browser", platform_service.estimate_mb(RENDER))]
    assert state.of(RENDER.name).failed == ""


def test_the_render_browsers_estimate_is_its_compose_limit(monkeypatch):
    import yaml

    import config
    for path in ("render-browser/docker-compose.yml", "docker-compose.yml"):
        services = yaml.safe_load((REPO / path).read_text())["services"]
        assert services["render-browser"]["mem_limit"] == RENDER.mem_limit, path
    monkeypatch.setattr(config, "SESSION_EST_HEAVY_MB", 2048)
    monkeypatch.delenv("OTODOCK_RENDER_MEM_LIMIT", raising=False)
    assert platform_service.estimate_mb(RENDER) == 1024
    monkeypatch.setenv("OTODOCK_RENDER_MEM_LIMIT", "4g")
    assert platform_service.estimate_mb(RENDER) == 2048, "at most one HEAVY session"


def test_a_tools_estimate_is_its_limit_at_most_one_heavy_session(monkeypatch):
    import config
    from services.mcp import compose_rewrite
    monkeypatch.setattr(config, "SESSION_EST_HEAVY_MB", 850)
    monkeypatch.setattr(compose_rewrite, "effective_memory_mb", lambda m: 512)
    assert lifecycle.tool_estimate_mb(object()) == 512
    monkeypatch.setattr(compose_rewrite, "effective_memory_mb", lambda m: 3072)
    assert lifecycle.tool_estimate_mb(object()) == 850
