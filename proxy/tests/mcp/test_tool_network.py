"""Each Docker tool's own network (``services/containers/tool_network.py``),
proved against a stand-in Docker: what the platform asks Docker to make,
join and remove, in what order, and what it leaves alone. Nothing here
reaches a real Docker.

Run: cd proxy && venv/bin/pytest tests/mcp/test_tool_network.py -v
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import yaml

import config
from core.config import deployment
from services.containers import door, platform_service, state, tool_network
from services.mcp import compose_rewrite, docker_manager

OWN = "own0c0ffee"
HOST = "srv-host"
# The socket proxy's answer to a road it does not allow (the daemon's info,
# a plugin), as the docker CLI prints it.
FORBIDDEN = ("Error response from daemon: <html><body><h1>403 Forbidden</h1>\n"
             "Request forbidden by administrative rules.\n</body></html>\n")


class FakeDocker:
    """``docker`` as ``platform_service._docker`` asks it, in the words the
    docker CLI prints through the install's socket proxy: the platform's own
    container by its host name (``hostname``: the host name it carries), the
    networks with their labels and members, and a compose ``ps`` of each
    project. ``down``: Docker does not answer."""

    def __init__(self, *, own: str | None = OWN, refuse: tuple[str, ...] = (), hostname: str = HOST):
        self.own, self.refuse, self.down, self.hostname = own, set(refuse), False, hostname
        self.inspect_error = ""   # a network inspect that fails for another reason than a missing network
        self.networks: dict[str, dict] = {}
        self.ps: dict[str, list[dict]] = {}
        self.calls: list[list[str]] = []
        self.joined_at: list[bool] = []

    def __call__(self, *args: str, timeout: float = 30):
        self.calls.append(list(args))
        if self.down:
            return self._out("", 1, "Cannot connect to the Docker daemon at tcp://docker-socket-proxy:2375")
        if args[0] == "inspect":
            # An inspect of no type: past a container, the CLI asks the
            # daemon's info and a plugin, which the socket proxy refuses.
            if self.own and args[-1] == HOST:
                return self._out(self.own, 0)
            return self._out("", 1, FORBIDDEN * 2)
        if args[:2] == ("container", "inspect"):
            if self.own and args[-1] == HOST:
                return self._out(json.dumps({"id": self.own, "hostname": self.hostname, "labels": {}}), 0)
            return self._out("", 1, f"Error response from daemon: No such container: {args[-1]}")
        if args[0] == "compose":
            project = args[args.index("-p") + 1]
            return self._out("\n".join(json.dumps(r) for r in self.ps.get(project, [])), 0)
        verb, rest = args[1], list(args[2:])
        if verb == "inspect" and self.inspect_error:
            return self._out("", 1, self.inspect_error)
        if verb == "inspect":
            net = self.networks.get(rest[0])
            return self._out(json.dumps([net]), 0) if net else self._out("", 1, f"network {rest[0]} not found")
        if verb == "ls":
            key = rest[rest.index("--filter") + 1].split("=", 1)[1]
            return self._out("\n".join(n for n, net in self.networks.items() if key in net["Labels"]), 0)
        if verb == "create":
            subnet = rest[rest.index("--subnet") + 1]
            if subnet in self.refuse:
                return self._out("", 1, "Pool overlaps with other one on this address space")
            labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "--label")
            self.networks[rest[-1]] = {"Name": rest[-1], "Labels": labels, "Containers": {},
                                       "IPAM": {"Config": [{"Subnet": subnet}]}}
            return self._out(rest[-1], 0)
        if verb == "connect":
            self.joined_at.append(tool_network._joined.is_set())
            self.networks[rest[-2]]["Containers"][rest[-1]] = {"Name": "proxy"}
            return self._out("", 0)
        if verb == "disconnect":
            self.networks[rest[-2]]["Containers"].pop(rest[-1], None)
            return self._out("", 0)
        if verb == "rm":
            self.networks.pop(rest[-1])
            return self._out(rest[-1], 0)
        raise AssertionError(f"an unexpected docker call: {args}")

    @staticmethod
    def _out(out: str, rc: int, err: str = ""):
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    def verbs(self) -> list[str]:
        return [" ".join(c[:2]) if c[0] in ("network", "container") else c[0] for c in self.calls]

    def label(self, tool: str, install: str | None = None) -> dict:
        return {tool_network.INSTALL_LABEL: install or config.INSTALL_ID, tool_network.TOOL_LABEL: tool}


@pytest.fixture
def docker(monkeypatch):
    """A Docker install whose answer about the platform's container is not
    read yet, every call going to the stand-in."""
    fake = FakeDocker()
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(platform_service, "_docker", fake)
    monkeypatch.setattr(platform_service.socket, "gethostname", lambda: HOST)
    monkeypatch.setattr(compose_rewrite, "_collect_used_subnets", lambda exclude_network=None: [
        n["IPAM"]["Config"][0]["Subnet"] for n in fake.networks.values()])
    compose_rewrite._picked_subnets.clear()
    state.reset_for_tests()
    tool_network.reset_for_tests(own=tool_network._UNASKED)
    yield fake
    state.reset_for_tests()
    compose_rewrite._picked_subnets.clear()


def _tool(tmp_path, name: str = "pages", *, helpers: dict | None = None, network: str = "otodock"):
    """A Docker tool installed by 2.0: its pull-form file on the shared network."""
    folder = tmp_path / name
    folder.mkdir()
    services = {name: {"image": f"ghcr.io/otodock/{name}:1", "networks": {"otodock": {"aliases": [name]}}},
                **{h: {"image": "postgres:17", "networks": {"otodock": {}}} for h in (helpers or {})}}
    (folder / "docker-compose.yml").write_text(yaml.safe_dump(
        {"services": services, "networks": {"otodock": {"external": True, "name": network}}}))
    return SimpleNamespace(name=name, mcp_dir=folder, project="", server=SimpleNamespace(
        runtime="docker", docker_compose="docker-compose.yml", image=f"ghcr.io/otodock/{name}:1",
        service_name=name, starts=""))


def _up_recorded(monkeypatch, fake: FakeDocker):
    """A compose ``up`` that works, noted among Docker's calls."""
    def run_up(manifest, args, timeout):
        fake.calls.append(["up", manifest.name, *args])
        return 0, ""
    monkeypatch.setattr(docker_manager, "_run_up", run_up)
    monkeypatch.setattr(docker_manager, "_record_compose_hash", lambda manifest: None)


def test_the_network_is_made_and_joined_before_each_start(tmp_path, docker, monkeypatch):
    _up_recorded(monkeypatch, docker)
    tool = _tool(tmp_path)
    network = f"otodock-{config.INSTALL_ID}-tool-pages".lower()
    assert docker_manager._compose_up(tool, ["up", "-d"], timeout=5) is True
    assert docker.verbs() == ["container inspect", "network inspect", "network create", "network inspect",
                              "network connect", "up"]
    made = docker.networks[network]
    assert made["Labels"] == docker.label("pages")
    assert made["IPAM"]["Config"][0]["Subnet"].startswith("10.201.")
    assert docker.calls[4] == ["network", "connect", "--alias", config.PROXY_SERVICE_NAME, network, OWN]
    # The next start finds it made and joined: one look, then the start.
    docker.calls.clear()
    assert docker_manager._compose_up(tool, ["up", "-d"], timeout=5) is True
    assert docker.verbs() == ["network inspect", "up"]
    # A subnet Docker refuses for an overlap is tried once more with the next.
    second = _tool(tmp_path, "notes")
    docker.refuse = {"10.201.1.0/24"}
    assert docker_manager._compose_up(second, ["up", "-d"], timeout=5) is True
    assert docker.networks[f"otodock-{config.INSTALL_ID}-tool-notes".lower()]["IPAM"]["Config"][0][
        "Subnet"] == "10.201.2.0/24"


def test_a_network_that_cannot_be_made_is_a_start_that_failed(tmp_path, docker, monkeypatch):
    _up_recorded(monkeypatch, docker)
    monkeypatch.setattr(config, "OTODOCK_MCP_ADDRESS_POOL", "10.201.0.0/24")
    docker.networks["elsewhere"] = {"Name": "elsewhere", "Labels": {}, "Containers": {},
                                    "IPAM": {"Config": [{"Subnet": "10.201.0.0/24"}]}}
    tool = _tool(tmp_path)
    assert docker_manager._compose_up(tool, ["up", "-d"], timeout=5) is False
    assert "up" not in docker.verbs()
    assert state.plain_cause("pages") == (
        "No free network is left in the tools' range, 10.201.0.0/24. "
        "An admin can set a wider OTODOCK_MCP_ADDRESS_POOL.")


def test_the_boot_joins_only_this_installs_networks(docker):
    ours = f"otodock-{config.INSTALL_ID}-tool-a".lower()
    docker.networks = {
        ours: {"Name": ours, "Labels": docker.label("a"), "Containers": {}},
        "otodock-other-tool-a": {"Name": "otodock-other-tool-a", "Labels": docker.label("a", "other"),
                                 "Containers": {}},
        "plain": {"Name": "plain", "Labels": {}, "Containers": {}},
    }
    tool_network.join_all()
    joined = [c[-2] for c in docker.calls if c[:2] == ["network", "connect"]]
    assert joined == [ours]
    assert docker.networks["otodock-other-tool-a"]["Containers"] == {}


def test_the_boot_joins_before_the_first_dial(docker, monkeypatch):
    """A call that comes while the boot joins waits for the join, then goes."""
    from services.mcp import mcp_registry
    ours = f"otodock-{config.INSTALL_ID}-tool-a".lower()
    docker.networks = {ours: {"Name": ours, "Labels": docker.label("a"), "Containers": {}}}
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {})
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: SimpleNamespace(name=name))
    seen: list[bool] = []
    monkeypatch.setattr(door, "_access_of", lambda *a: seen.append(tool_network._joined.is_set()))
    tool_network._joined.clear()

    async def scenario():
        call = asyncio.create_task(door.step("s1", "a", SimpleNamespace(manifest="a"), "POST", "", b"",
                                             [], b"{}"))
        await asyncio.sleep(0.2)
        assert not call.done(), "the call waits for the join"
        booting = threading.Thread(target=tool_network.boot)
        booting.start()
        await call
        booting.join()
    asyncio.run(scenario())
    assert docker.joined_at == [False] and seen == [True]


def test_a_removal_leaves_and_removes_the_network(tmp_path, docker, monkeypatch):
    import subprocess
    tool = _tool(tmp_path)
    ours = f"otodock-{config.INSTALL_ID}-tool-pages".lower()
    docker.networks[ours] = {"Name": ours, "Labels": docker.label("pages"), "Containers": {OWN: {}}}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert docker_manager.stop_container(tool) is True
    assert ours in docker.networks, "a Stop keeps it"
    compose_rewrite._picked_subnets[ours] = "10.201.0.0/24"
    assert docker_manager.remove_container(tool, prune_image=False) is True
    assert docker.verbs() == ["network inspect", "network disconnect", "network rm"]
    assert ours not in docker.networks and ours not in compose_rewrite._picked_subnets
    # A network of that name that is not this tool's is never removed.
    docker.networks[ours] = {"Name": ours, "Labels": docker.label("other-tool"), "Containers": {}}
    docker.calls.clear()
    assert docker_manager.remove_container(tool, prune_image=False) is True
    assert docker.verbs() == ["network inspect"] and ours in docker.networks


def test_the_subnet_scan_reads_docker_through_the_socket_proxy(monkeypatch):
    seen: list[dict] = []

    def run(cmd, **kw):
        seen.append(kw.get("env") or {})
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(compose_rewrite.subprocess, "run", run)
    assert compose_rewrite._collect_used_subnets() == []
    assert seen and seen[0]["DOCKER_HOST"] == (
        f"tcp://{config.DOCKER_SOCKET_PROXY_HOST}:{config.DOCKER_SOCKET_PROXY_PORT}")


def test_no_own_container_keeps_the_shared_network_and_tells_the_admins(tmp_path, docker, monkeypatch, temp_db):
    """Docker answers that no container carries the host name: the tools stay
    on the install's shared network, no network is made, every tool starts,
    and the admins are told once, not again at the next process."""
    from services.notifications import notification_manager
    told: list[dict] = []
    monkeypatch.setattr(notification_manager, "fire_from_thread", lambda **kw: told.append(kw))
    _up_recorded(monkeypatch, docker)
    docker.own = None
    tool = _tool(tmp_path)
    before = (tool.mcp_dir / "docker-compose.yml").read_text()
    assert compose_rewrite.ensure_pull_compose(tool) is True   # the header and the hardening, same network
    after = yaml.safe_load((tool.mcp_dir / "docker-compose.yml").read_text())
    assert after["networks"] == {"otodock": {"external": True, "name": config.OTODOCK_NETWORK}}
    assert before != (tool.mcp_dir / "docker-compose.yml").read_text()
    assert docker_manager._compose_up(tool, ["up", "-d"], timeout=5) is True
    assert docker.verbs() == ["container inspect", "up"]
    assert [t["body"] for t in told] == [tool_network.SHARED_NOTICE]
    assert told[0]["scope"] == "admin"
    tool_network.reset_for_tests(own=tool_network._UNASKED)   # the next process
    assert tool_network.network_for(tool) == config.OTODOCK_NETWORK
    assert len(told) == 1


def test_a_failed_read_of_docker_changes_no_file_and_moves_no_tool(tmp_path, docker, monkeypatch, temp_db):
    """Docker does not answer: no file changes, no network is made, the start
    fails as any Docker failure does and no admin is told; the next start,
    with Docker back, asks again."""
    from services.notifications import notification_manager
    told: list[dict] = []
    monkeypatch.setattr(notification_manager, "fire_from_thread", lambda **kw: told.append(kw))
    _up_recorded(monkeypatch, docker)
    monkeypatch.setattr(docker_manager, "_inject_mcp_env", lambda manifest: False)
    docker.down = True
    tool = _tool(tmp_path)
    before = (tool.mcp_dir / "docker-compose.yml").read_text()
    assert docker_manager.start_container(tool) is False
    assert (tool.mcp_dir / "docker-compose.yml").read_text() == before
    assert "up" not in docker.verbs() and told == []
    assert state.plain_cause("pages") == str(tool_network.NotAnswered())
    docker.down = False
    monkeypatch.setattr(docker_manager, "_run_compose_streaming", lambda *a, **k: (0, ""))
    assert docker_manager.start_container(tool) is True
    written = yaml.safe_load((tool.mcp_dir / "docker-compose.yml").read_text())
    assert written["networks"]["otodock"]["name"] == f"otodock-{config.INSTALL_ID}-tool-pages".lower()


def test_on_bare_metal_nothing_is_asked_of_docker(tmp_path, docker, monkeypatch):
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    _up_recorded(monkeypatch, docker)
    tool = _tool(tmp_path)
    assert docker_manager._compose_up(tool, ["up", "-d"], timeout=5) is True
    tool_network.join_all()
    tool_network.remove(tool)
    asyncio.run(tool_network.joined())
    assert docker.verbs() == ["up"]


def _boot_rig(monkeypatch, tools: dict) -> tuple[list[str], list[str], list[dict]]:
    """A boot over ``tools`` whose files all changed: the tools it stops,
    the ones it makes again, and the admins' notices."""
    from services.mcp import mcp_registry
    from services.notifications import notification_manager
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: tools)
    monkeypatch.setattr(docker_manager, "_compose_drifted", lambda m: True)
    stopped: list[str] = []
    recreated: list[str] = []
    told: list[dict] = []
    monkeypatch.setattr(docker_manager, "stop_container", lambda m: stopped.append(m.name) or True)
    monkeypatch.setattr(docker_manager, "restart_container", lambda m, **k: recreated.append(m.name) or True)
    monkeypatch.setattr(notification_manager, "fire_from_thread", lambda **kw: told.append(kw))
    return stopped, recreated, told


def test_at_the_boot_a_tool_whose_helper_carries_another_tools_name_is_stopped(tmp_path, docker, monkeypatch):
    """A pair installed before: the tool whose helper answers to the other's
    name is stopped at the boot, running or asleep with that helper up, so
    nothing of it answers on the shared network; the other moves as before."""
    browser = _tool(tmp_path, "browser")
    pages = _tool(tmp_path, "pages", helpers={"browser": {}})
    stopped, recreated, told = _boot_rig(monkeypatch, {"browser": browser, "pages": pages})
    for running in ({"browser", "pages"}, {"browser"}):
        stopped.clear()
        recreated.clear()
        told.clear()
        monkeypatch.setattr(docker_manager, "container_state", lambda m, r=running: (
            docker_manager.RUNNING if m.name in r else docker_manager.STOPPED, []))
        docker.ps = {docker_manager._project_name(pages): [
            {"Service": "pages", "State": "running" if "pages" in running else "exited"},
            {"Service": "browser", "State": "running"}]}
        tool_network.boot()
        assert stopped == ["pages"] and recreated == ["browser"]
        assert state.plain_cause("pages") == ("Its helper browser carries the service name of the browser tool. "
                                              "Remove one of the two tools.")
        [notice] = told
        assert (notice["title"], notice["scope"]) == ("A Docker tool was stopped", "admin")
        assert notice["body"] == tool_network.STOPPED_NOTICE.format(tool="pages", why=state.plain_cause("pages"))


def test_at_the_boot_a_tool_that_answers_to_a_platform_services_name_is_stopped(tmp_path, docker, monkeypatch):
    """A tool installed before whose helper carries a platform service's name
    as its host name (the database's) is stopped at the boot as a tool that
    answers to another tool's name is, running or asleep with that helper up:
    its page says why and the admins are told."""
    pages = _tool(tmp_path, "pages", helpers={"cache": {}})
    compose = yaml.safe_load((pages.mcp_dir / "docker-compose.yml").read_text())
    compose["services"]["cache"]["hostname"] = "otodock-postgres"
    (pages.mcp_dir / "docker-compose.yml").write_text(yaml.safe_dump(compose))
    stopped, recreated, told = _boot_rig(monkeypatch, {"pages": pages})
    for running in (True, False):
        stopped.clear()
        told.clear()
        monkeypatch.setattr(docker_manager, "container_state", lambda m, r=running: (
            docker_manager.RUNNING if r else docker_manager.STOPPED, []))
        docker.ps = {docker_manager._project_name(pages): [
            {"Service": "pages", "State": "running" if running else "exited"},
            {"Service": "cache", "State": "running"}]}
        tool_network.boot()
        assert stopped == ["pages"] and recreated == []
        assert "hostname 'otodock-postgres' collides with a reserved platform" in state.plain_cause("pages")
        [notice] = told
        assert (notice["title"], notice["scope"]) == ("A Docker tool was stopped", "admin")
        assert notice["body"] == tool_network.STOPPED_NOTICE.format(tool="pages", why=state.plain_cause("pages"))


def test_at_the_boot_another_refusal_leaves_a_running_tool_and_tells_the_admins(tmp_path, docker, monkeypatch):
    """A running tool whose file this platform refuses for any reason but a
    name another tool answers to: nothing of it is stopped or made again,
    its page reads nothing new, and the admins are told."""
    pages = _tool(tmp_path, "pages")
    compose = yaml.safe_load((pages.mcp_dir / "docker-compose.yml").read_text())
    compose["services"]["pages"]["extends"] = {"service": "x"}   # a key the rewrite refuses
    (pages.mcp_dir / "docker-compose.yml").write_text(yaml.safe_dump(compose))
    stopped, recreated, told = _boot_rig(monkeypatch, {"pages": pages})
    monkeypatch.setattr(docker_manager, "container_state", lambda m: (docker_manager.RUNNING, []))
    tool_network.boot()
    assert stopped == [] and recreated == [] and state.plain_cause("pages") == ""
    [notice] = told
    assert (notice["title"], notice["scope"]) == ("A Docker tool was not moved", "admin")
    assert notice["body"].startswith("The pages tool still runs as before. It will not start again until "
                                     "this is fixed: pages: MCP compose service 'pages' sets ['extends']")


class _SocketProxyAPI(BaseHTTPRequestHandler):
    """A Docker API that answers as the install's socket proxy does: the
    roads it allows (ping, version, containers, images, networks, volumes)
    with Docker's own words, every other (the daemon's info, a plugin) with
    its 403 page. ``containers``: the containers by name."""

    containers: dict[str, dict] = {}
    seen: list[str] = []

    def log_message(self, *_a) -> None:
        return

    def _send(self, code: int, body: object, kind: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Api-Version", "1.47")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = re.sub(r"^/v[0-9.]+", "", self.path.split("?")[0])
        self.seen.append(path)
        if path == "/_ping":
            return self._send(200, b"OK", "text/plain")
        if path == "/version":
            return self._send(200, {"ApiVersion": "1.47", "MinAPIVersion": "1.24", "Version": "27.0.0"})
        found = re.match(r"^/containers/([^/]+)/json$", path)
        if found:
            c = self.containers.get(found.group(1))
            return self._send(200, c) if c else self._send(404, {"message": f"No such container: {found.group(1)}"})
        for road, word in (("images", "image"), ("networks", "network"), ("volumes", "volume")):
            if path.startswith(f"/{road}/"):
                return self._send(404, {"message": f"No such {word}: {path.split('/')[2]}"})
        return self._send(403, FORBIDDEN.removeprefix("Error response from daemon: ").encode(), "text/html")


@pytest.mark.skipif(shutil.which("docker") is None, reason="no docker CLI on this machine")
def test_the_platforms_container_is_read_through_the_socket_proxy(tmp_path, monkeypatch):
    """The docker CLI itself, pointed at a stand-in that answers as the socket
    proxy does (no daemon is reached): a host name that is no container reads
    as "no container of its own" after one question, a container whose host
    name is another is not taken, and the platform's own is."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SocketProxyAPI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(config, "DOCKER_SOCKET_PROXY_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "DOCKER_SOCKET_PROXY_PORT", server.server_address[1])
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(platform_service.socket, "gethostname", lambda: HOST)
    monkeypatch.setattr(_SocketProxyAPI, "containers", {})
    monkeypatch.setattr(_SocketProxyAPI, "seen", [])
    try:
        assert platform_service.own_container() == ""
        assert [p for p in _SocketProxyAPI.seen if p != "/_ping"] == [f"/containers/{HOST}/json"]
        mine = {"Id": "f00dcafe", "Name": f"/{HOST}", "Config": {"Hostname": HOST, "Labels": {"k": "v"}}}
        _SocketProxyAPI.containers[HOST] = {**mine, "Config": {"Hostname": "another", "Labels": {}}}
        assert platform_service.own_container() == ""
        _SocketProxyAPI.containers[HOST] = mine
        assert platform_service.own_container() == "f00dcafe"
    finally:
        server.shutdown()


def test_a_container_that_carries_another_host_name_is_not_the_platforms(tmp_path, docker, monkeypatch, temp_db):
    """A container answers to the server's host name but carries another as
    its own: it is not taken, so no tool network is joined under the
    server's name, and the tools keep the shared network."""
    from services.notifications import notification_manager
    monkeypatch.setattr(notification_manager, "fire_from_thread", lambda **kw: None)
    docker.hostname = "another"
    assert tool_network.own_container() == ""
    assert tool_network.network_for(_tool(tmp_path)) == config.OTODOCK_NETWORK
    assert "network connect" not in docker.verbs()


def test_a_join_the_boot_could_not_make_is_made_at_the_next_start(tmp_path, docker, monkeypatch):
    """Docker did not answer in the boot's first seconds: the networks of
    the tools that run are joined at the next start that finds the
    platform's container, theirs included, not only its own."""
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {})
    other = f"otodock-{config.INSTALL_ID}-tool-search".lower()
    docker.networks[other] = {"Name": other, "Labels": docker.label("search"), "Containers": {},
                              "IPAM": {"Config": [{"Subnet": "10.201.9.0/24"}]}}
    docker.down = True
    tool_network.boot()
    assert docker.networks[other]["Containers"] == {}
    docker.down = False
    _up_recorded(monkeypatch, docker)
    assert docker_manager._compose_up(_tool(tmp_path), ["up", "-d"], timeout=5) is True
    assert list(docker.networks[other]["Containers"]) == [OWN]


def test_the_door_opens_after_the_join_not_after_the_moves(docker, monkeypatch):
    """A tool's move that takes long holds no call: the door waits for the
    boot's join alone."""
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {"pages": SimpleNamespace(name="pages")})
    from services.containers import lifecycle
    monkeypatch.setattr(lifecycle, "managed", lambda m: True)
    moving = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(tool_network, "move", lambda m: moving.set() or release.wait(10))
    tool_network._joined.clear()
    booting = threading.Thread(target=tool_network.boot)
    booting.start()
    try:
        assert moving.wait(5)

        async def call():
            await asyncio.wait_for(tool_network.joined(), 2)
        asyncio.run(call())
    finally:
        release.set()
        booting.join()


def test_a_network_docker_does_not_describe_fails_the_start(tmp_path, docker, monkeypatch):
    """A network inspect that fails for another reason than a missing
    network is no missing network: no network is made, and the start fails
    with Docker's words."""
    _up_recorded(monkeypatch, docker)
    docker.inspect_error = "Error response from daemon: permission denied"
    assert docker_manager._compose_up(_tool(tmp_path), ["up", "-d"], timeout=5) is False
    assert "network create" not in docker.verbs() and "up" not in docker.verbs()
    assert "permission denied" in state.plain_cause("pages")


def test_the_admins_are_told_again_after_a_start_found_the_container(docker, monkeypatch, temp_db):
    """Told once while the tools share one network; a later start that finds
    the platform's container clears it, so the next time they share one
    network the admins are told again."""
    from services.notifications import notification_manager
    told: list[dict] = []
    monkeypatch.setattr(notification_manager, "fire_from_thread", lambda **kw: told.append(kw))
    for own in (None, None, OWN, None):
        docker.own = own
        tool_network.reset_for_tests(own=tool_network._UNASKED)   # a process of its own
        tool_network.own_container()
    assert [t["body"] for t in told] == [tool_network.SHARED_NOTICE] * 2


def test_a_tools_wake_for_the_platform_waits_for_the_boots_join(docker, monkeypatch):
    """``door.ready`` (a render, a download) dials a tool only once the boot
    has joined its networks."""
    woken: list[str] = []

    async def awake(manifest, deadline):
        woken.append(manifest.name)
        return ""
    monkeypatch.setattr(door, "_awake", awake)
    tool_network._joined.clear()

    async def scenario():
        dial = asyncio.create_task(door.ready(SimpleNamespace(name="pages")))
        await asyncio.sleep(0.3)
        assert woken == [], "no dial before the join"
        tool_network._joined.set()
        assert await asyncio.wait_for(dial, 5) == ""
    asyncio.run(scenario())
    assert woken == ["pages"]


def test_the_standing_line_says_it_only_once_docker_answered_there_is_no_container():
    tool_network.reset_for_tests(own=tool_network._UNASKED)
    assert tool_network.shares_network() and tool_network.shared_notice() == ""
    tool_network.reset_for_tests(own="")
    assert tool_network.shared_notice() == tool_network.SHARED_NOTICE
    tool_network.reset_for_tests(own="0123456789ab")
    assert tool_network.shared_notice() == ""
