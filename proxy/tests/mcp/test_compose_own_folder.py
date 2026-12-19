"""A Docker tool's container never gets the tool's own folder, its compose
file or its ``.env``, on an install without Docker Compose
(``services/containers/compose_own_folder``)."""

from __future__ import annotations

import types

import pytest
import yaml

import config
from core.config import deployment
from services.containers import compose_own_folder as own
from services.mcp import compose_rewrite as cr
from tests._paths import REPO_ROOT


@pytest.fixture
def tool(tmp_path, monkeypatch):
    """A Docker tool in a tools folder, with a sub-folder of its own, a link
    inside it to a harmless place, and the platform's agents folder."""
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    monkeypatch.delenv("HOST_AGENTS_DIR", raising=False)
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    mcp_dir = tmp_path / "mcps" / "camoufox"
    (mcp_dir / "screenshots").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (mcp_dir / "data").symlink_to(tmp_path / "elsewhere")
    (mcp_dir / ".env").write_text("A=1\n")
    server = types.SimpleNamespace(runtime="docker", docker_compose="docker-compose.yml", service_name="",
                                   image="x")
    return types.SimpleNamespace(name="camoufox", mcp_dir=mcp_dir, server=server)


def verdict(m, compose, override=None, **kw) -> str:
    """The sentence the tool is refused with, or "" when it runs."""
    path = m.mcp_dir / m.server.docker_compose
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(compose if isinstance(compose, str) else yaml.safe_dump(compose))
    if override is not None:
        (m.mcp_dir / "docker-compose.override.yml").write_text(
            override if isinstance(override, str) else yaml.safe_dump(override))
    try:
        own.check_own_folder(m, **kw)
    except ValueError as e:
        return str(e)
    return ""


def _svc(*volumes, **more):
    return {"services": {"camoufox": {"image": "x", "volumes": list(volumes), **more}}}


@pytest.mark.parametrize("label, compose", [
    ("the tool's folder", _svc("./:/data")),
    ("the tool's folder, plainly", _svc(".:/data")),
    ("the folder above it", _svc("../:/up")),
    ("the install's root", _svc("../../..:/root")),
    ("its .env", _svc("./.env:/e")),
    ("its compose file", _svc("./docker-compose.yml:/c:ro")),
    ("the override beside it", _svc("./docker-compose.override.yml:/o")),
    ("the tool's folder, long form", _svc({"type": "bind", "source": ".", "target": "/data"})),
    ("the tool's folder, a long form of another type", _svc({"type": "npipe", "source": ".", "target": "/p"})),
    ("a secret's file", {**_svc(), "secrets": {"s": {"file": ".env"}}}),
    ("a config's file", {**_svc(), "configs": {"c": {"file": "./docker-compose.yml"}}}),
])
def test_a_setup_that_gives_its_container_the_tools_own_files_is_refused(tool, label, compose):
    assert verdict(tool, compose) == own.FOUND, label


def test_the_absolute_forms_of_the_tools_own_files_are_refused(tool, tmp_path):
    for src in (tool.mcp_dir, tool.mcp_dir / ".env", tool.mcp_dir / "docker-compose.yml", tmp_path):
        assert verdict(tool, _svc(f"{src}:/x")) == own.FOUND, src


def test_a_link_outside_the_tools_folder_that_names_it_is_refused(tool, tmp_path):
    """Placed by its real path too: a link elsewhere that names the tool's
    folder or its .env."""
    (tmp_path / "to-the-tool").symlink_to(tool.mcp_dir)
    (tmp_path / "to-the-env").symlink_to(tool.mcp_dir / ".env")
    assert verdict(tool, _svc(f"{tmp_path / 'to-the-tool'}:/x")) == own.FOUND
    assert verdict(tool, _svc(f"{tmp_path / 'to-the-env'}:/e")) == own.FOUND


def test_a_compose_in_a_sub_folder_keeps_the_env_beside_it_out(tool):
    tool.server.docker_compose = "docker/compose.yml"
    assert verdict(tool, _svc("./.env:/e")) == own.FOUND
    assert verdict(tool, _svc("./compose.yml:/c")) == own.FOUND
    assert verdict(tool, _svc("../.env:/e")) == own.FOUND


@pytest.mark.parametrize("label, compose", [
    ("a variable", _svc("${HOME}/x:/h")),
    ("a bare variable", _svc("$PWD:/p")),
    ("a variable with a default", _svc("${DATA_DIR:-./data}:/data")),
    ("an entry that is one variable", _svc("${VOLUME}")),
    ("a long form whose type is a variable", _svc({"type": "${KIND}", "source": "./", "target": "/d"})),
    ("a long form whose source is a variable", _svc({"type": "bind", "source": "${SRC}", "target": "/d"})),
    ("a link inside the tool's folder", _svc("./data:/data")),
    ("driver options", {**_svc(), "volumes": {"v": {"driver_opts": {"device": "/"}}}}),
    ("a driver other than local", {**_svc(), "volumes": {"v": {"driver": "other"}}}),
    ("include", {**_svc(), "include": ["other.yml"]}),
    ("extends.file", _svc(extends={"file": "../other.yml", "service": "s"})),
])
def test_a_setup_the_judge_cannot_place_is_refused_and_says_so(tool, label, compose):
    assert verdict(tool, compose) == own.UNCHECKED, label


@pytest.mark.parametrize("label, compose", [
    ("a folder inside its folder", _svc("./screenshots:/screenshots")),
    ("a named volume", {**_svc("cache:/cache"), "volumes": {"cache": None}}),
    ("a volume with its own name", {**_svc("cache:/cache"), "volumes": {"cache": {"name": "shared_cache"}}}),
    ("an external volume", {**_svc("cache:/cache"), "volumes": {"cache": {"external": True}}}),
    ("a local volume with labels", {**_svc("cache:/c"), "volumes": {"cache": {"driver": "local", "labels": {}}}}),
    ("a volume, long form", _svc({"type": "volume", "source": "cache", "target": "/c"})),
    ("a tmpfs, long form", _svc({"type": "tmpfs", "target": "/t"})),
    ("a file inside its folder", _svc("./welcome.js:/w.js:ro")),
    ("a place outside that holds none", _svc("/srv/shared:/s")),
    ("an anonymous volume", _svc("/data")),
    ("a secret from the environment", {**_svc(), "secrets": {"s": {"environment": "TOKEN"}}}),
])
def test_a_setup_that_keeps_its_files_apart_runs(tool, label, compose):
    assert verdict(tool, compose) == "", label


def test_docker_compose_modes_own_rule_still_refuses_named_and_external_volumes():
    for spec in ({"name": "shared"}, {"external": True}):
        with pytest.raises(ValueError):
            cr._reject_manifest_volume_declarations({"volumes": {"v": spec}}, "camoufox")


# The agents tree: the form passes only with the platform's agents folder.

_AGENTS = "${HOST_AGENTS_DIR:-../../../agents}:/agents:rw"


def test_the_agents_tree_form_passes_with_the_platforms_agents_folder(tool):
    (tool.mcp_dir / ".env").write_text(f"HOST_AGENTS_DIR={config.AGENTS_DIR}\n")
    assert verdict(tool, _svc(_AGENTS)) == ""
    assert verdict(tool, _svc({"type": "bind", "source": "${HOST_AGENTS_DIR}", "target": "/agents"})) == ""
    (tool.mcp_dir / ".env").write_text(f"export HOST_AGENTS_DIR='{config.AGENTS_DIR}'\n")
    assert verdict(tool, _svc(_AGENTS)) == ""


@pytest.mark.parametrize("label, env, form", [
    ("no value, and a default that is not the agents folder", "A=1\n", _AGENTS),
    ("no value and no default", "A=1\n", "${HOST_AGENTS_DIR}:/agents"),
    ("an empty value where only an unset one takes the default", "HOST_AGENTS_DIR=\n", "${HOST_AGENTS_DIR-.}:/a"),
    ("a value that names a variable", "HOST_AGENTS_DIR=${HOME}\n", _AGENTS),
    ("another folder", "HOST_AGENTS_DIR=/srv/shared\n", _AGENTS),
])
def test_the_agents_tree_form_with_another_value_is_refused(tool, label, env, form):
    (tool.mcp_dir / ".env").write_text(env)
    assert verdict(tool, _svc(form)) == own.UNCHECKED, label


@pytest.mark.parametrize("env", ["HOST_AGENTS_DIR=.\n", "HOST_AGENTS_DIR=..\n", "HOST_AGENTS_DIR=./.env\n"])
def test_the_agents_tree_form_that_names_the_tools_own_files_says_what_it_found(tool, env):
    (tool.mcp_dir / ".env").write_text(env)
    assert verdict(tool, _svc(_AGENTS)) == own.FOUND


def test_the_proxys_own_environment_fills_the_form_first(tool, tmp_path, monkeypatch):
    (tool.mcp_dir / ".env").write_text(f"HOST_AGENTS_DIR={config.AGENTS_DIR}\n")
    monkeypatch.setenv("HOST_AGENTS_DIR", str(tmp_path / "elsewhere"))
    assert verdict(tool, _svc(_AGENTS)) == own.UNCHECKED


def test_every_env_file_compose_could_read_must_give_the_agents_folder(tool):
    """A compose in a sub-folder: the .env beside it and the one OtoDock
    writes in the tool's folder both count."""
    tool.server.docker_compose = "docker/compose.yml"
    (tool.mcp_dir / ".env").write_text(f"HOST_AGENTS_DIR={config.AGENTS_DIR}\n")
    assert verdict(tool, _svc("${HOST_AGENTS_DIR}:/agents")) == own.UNCHECKED
    (tool.mcp_dir / "docker" / ".env").write_text(f"HOST_AGENTS_DIR={config.AGENTS_DIR}\n")
    assert verdict(tool, _svc("${HOST_AGENTS_DIR}:/agents")) == ""


def test_at_an_install_the_tools_declared_values_count_as_its_env(tool):
    (tool.mcp_dir / ".env").unlink()
    assert verdict(tool, _svc(_AGENTS)) == own.UNCHECKED
    assert verdict(tool, _svc(_AGENTS), declared={"HOST_AGENTS_DIR": str(config.AGENTS_DIR)}) == ""


# The second file of the run, and the files the judge cannot read.

def test_the_override_beside_the_compose_is_judged_too(tool):
    assert verdict(tool, _svc("./screenshots:/s"), override=_svc("./:/data")) == own.FOUND
    assert verdict(tool, _svc("./screenshots:/s"), override=_svc("${X}:/data")) == own.UNCHECKED
    platform_written = {"services": {"camoufox": {"container_name": "c", "restart": "unless-stopped"}},
                        "networks": {"default": {"ipam": {"config": [{"subnet": "10.201.1.0/24"}]}}}}
    assert verdict(tool, _svc("./screenshots:/s"), override=platform_written) == ""
    assert verdict(tool, _svc("./screenshots:/s"), override="") == ""


def test_the_run_names_exactly_the_files_the_judge_reads(tool):
    from services.mcp import docker_manager
    verdict(tool, _svc("./screenshots:/s"), override=_svc())
    files = own.compose_files(tool)
    assert files == [tool.mcp_dir / "docker-compose.yml", tool.mcp_dir / "docker-compose.override.yml"]
    cmd = docker_manager._compose_cmd(tool, "up")
    assert [cmd[i + 1] for i, part in enumerate(cmd) if part == "-f"] == [str(p) for p in files]


@pytest.mark.parametrize("compose, override", [
    ("services: [unclosed", None),
    ("- a list", None),
    (_svc("./screenshots:/s"), "services: {camoufox: [unclosed"),
])
def test_a_file_the_judge_cannot_read_is_refused_without_its_parsers_text(tool, compose, override):
    assert verdict(tool, compose, override) == own.UNREADABLE


def test_the_rule_runs_only_without_docker_compose(tool, monkeypatch):
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    assert verdict(tool, _svc("./:/data")) == ""
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    assert verdict(tool, _svc("./:/data")) == own.FOUND


def _judged_at_install(root, monkeypatch, agents) -> list[str]:
    """Each Docker tool under ``root`` with a compose file, judged as its
    install judges it: with the values its manifest declares."""
    from services.mcp import docker_manager, mcp_manifest_parse
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    judged = []
    for path in sorted(root.glob("*/manifest.json")):
        m = mcp_manifest_parse._parse_manifest(path)
        if m is None or not getattr(m.server, "docker_compose", ""):
            continue
        own.check_own_folder(m, declared=docker_manager.declared_env(m))
        judged.append(m.name)
    return judged


def test_every_shipped_docker_tool_passes_at_its_install(monkeypatch, tmp_path):
    assert "file-tools" in _judged_at_install(REPO_ROOT / "mcps" / "custom", monkeypatch, tmp_path)


@pytest.mark.parametrize("catalog", [REPO_ROOT.parent / "otodock-community-mcps-prep",
                                     REPO_ROOT.parent / "otodock-community-mcps"], ids=lambda p: p.name)
def test_every_docker_tool_of_a_catalog_passes_at_its_install(catalog, monkeypatch, tmp_path):
    if not catalog.is_dir():
        pytest.skip(f"{catalog.name} is not checked out beside this repository")
    assert _judged_at_install(catalog, monkeypatch, tmp_path)


# What the judge cannot read as Compose reads it is refused, never imitated.

@pytest.mark.parametrize("src", ["~nobody-here/data", "~nobody-here", "./data$$x", "/srv/a$$b"])
def test_a_source_the_judge_cannot_read_as_compose_does_is_refused(tool, src):
    assert verdict(tool, _svc(f"{src}:/d")) == own.UNCHECKED, src


def test_a_source_in_the_home_is_placed_in_the_home(tool, monkeypatch):
    monkeypatch.setenv("HOME", str(tool.mcp_dir))
    assert verdict(tool, _svc("~/:/home")) == own.FOUND
    assert verdict(tool, _svc("~:/home")) == own.FOUND
    assert verdict(tool, _svc("~/screenshots:/s")) == ""


@pytest.mark.parametrize("label, text", [
    ("a NAME: value line", "HOST_AGENTS_DIR: /srv/elsewhere\n"),
    ("a first line behind a byte order mark", "\ufeffHOST_AGENTS_DIR=/srv/elsewhere\n"),
    ("a value over two lines", "A='one\ntwo'\n"),
])
def test_a_values_file_with_a_line_the_judge_cannot_read_is_refused(tool, label, text):
    """The form's own default would be the agents folder: a line read
    otherwise than Compose reads it never lets the default pass."""
    (tool.mcp_dir / ".env").write_text(text, encoding="utf-8")
    assert verdict(tool, _svc(f"${{HOST_AGENTS_DIR:-{config.AGENTS_DIR}}}:/agents")) == own.UNCHECKED, label


def test_a_values_file_as_otodock_writes_it_passes(tool):
    (tool.mcp_dir / ".env").write_text(
        "PROXY_URL=http://host.docker.internal:8400\n"
        f"HOST_AGENTS_DIR={config.AGENTS_DIR}\n"
        "WOPI_BASE_URL=\nMCP_PORT=8932\nSITE_NAME='Acme \\'docs\\''\n"
        "ENABLED_TOOLS_FLAG=\nENABLED_TOOLS_REGEX='^(read|list)_'\n", encoding="utf-8")
    assert verdict(tool, _svc(_AGENTS)) == ""
