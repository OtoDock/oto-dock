"""The memory limit of each Docker tool (``compose_rewrite.memory_limit`` and
the admin's route): a managed install's forced sizes first, else the admin's
choice, applied to the tool's own service alone, on Docker in its rewritten
file and on bare metal in its override; with nothing chosen the file is
today's, and clearing a choice gives the tool's own limit back. A running
tool takes a new limit at once (``lifecycle.update_memory``), with no
restart and none at its next start; Docker is a fake that answers.

Run: cd proxy && venv/bin/pytest tests/mcp/test_tool_memory.py -v
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from core.config import deployment
from services.mcp import compose_rewrite as cr

COMPOSE = {"services": {
    "tool": {"image": "ghcr.io/otodock/tool:1", "mem_limit": "3g", "memswap_limit": "3g",
             "mem_reservation": "4g"},
    "helper": {"image": "ghcr.io/otodock/helper:1"},
}}


def _manifest(tmp_path, compose=COMPOSE, name="tool"):
    (tmp_path / "docker-compose.yml").write_text(yaml.safe_dump(compose))
    return SimpleNamespace(name=name, mcp_dir=tmp_path, server=SimpleNamespace(
        runtime="docker", docker_compose="docker-compose.yml", image="ghcr.io/otodock/tool:1",
        service_name=name))


@pytest.fixture
def chosen(monkeypatch):
    """The admin's stored choice per tool, as a test sets it; nothing forced."""
    from storage.mcp import mcp_store
    table: dict[str, str] = {}
    monkeypatch.setattr(mcp_store, "get_mem_limit", lambda name: table.get(name, ""))
    monkeypatch.setattr(config, "forced_settings", lambda: {})
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    return table


@pytest.fixture
def t2(monkeypatch):
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(config, "OTODOCK_NETWORK", "otodock")


def _written(tmp_path) -> dict:
    return yaml.safe_load((tmp_path / "docker-compose.yml").read_text())


def test_a_choice_is_the_tools_own_service_and_clearing_gives_its_own_back(tmp_path, t2, chosen):
    m = _manifest(tmp_path)
    assert cr.ensure_pull_compose(m) is True
    today = _written(tmp_path)
    assert cr.ensure_pull_compose(m) is False, "nothing chosen: today's file, a fixed point"
    chosen["tool"] = "6g"
    assert cr.ensure_pull_compose(m) is True
    limited = _written(tmp_path)
    tool, helper = limited["services"]["tool"], limited["services"]["helper"]
    assert (tool["mem_limit"], tool["memswap_limit"], tool["mem_reservation"]) == ("6g", "6g", "4g")
    assert helper["mem_limit"] == today["services"]["helper"]["mem_limit"], "a helper keeps its own"
    assert cr.ensure_pull_compose(m) is False, "a choice is a fixed point too"
    assert cr.own_memory_mb(m) == 3072, "the tool's own is read from beside the choice"
    chosen["tool"] = ""
    assert cr.ensure_pull_compose(m) is True
    assert _written(tmp_path) == today


def test_a_reservation_above_the_choice_is_lowered_and_a_deploy_limit_follows(tmp_path, t2, chosen):
    compose = {"services": {"tool": {
        "image": "ghcr.io/otodock/tool:1", "mem_reservation": "4g",
        "deploy": {"resources": {"limits": {"memory": "8g"}, "reservations": {"memory": "3g"}}}}}}
    m = _manifest(tmp_path, compose)
    chosen["tool"] = "2g"
    cr.ensure_pull_compose(m)
    tool = _written(tmp_path)["services"]["tool"]
    assert (tool["mem_limit"], tool["memswap_limit"], tool["mem_reservation"]) == ("2g", "2g", "2g")
    assert tool["deploy"]["resources"] == {"limits": {"memory": "2g"}, "reservations": {"memory": "2g"}}
    chosen["tool"] = ""
    cr.ensure_pull_compose(m)
    tool = _written(tmp_path)["services"]["tool"]
    assert "mem_limit" not in tool and tool["mem_reservation"] == "4g"
    assert tool["deploy"]["resources"] == {"limits": {"memory": "8g"}, "reservations": {"memory": "3g"}}


def test_an_interpolated_own_limit_is_read_as_compose_reads_it_and_kept(tmp_path, t2, chosen, monkeypatch):
    compose = {"services": {"tool": {"image": "ghcr.io/otodock/tool:1",
                                     "mem_limit": "${TOOL_MEM_LIMIT:-3g}", "memswap_limit": "${TOOL_MEM_LIMIT:-3g}"}}}
    m = _manifest(tmp_path, compose)
    monkeypatch.delenv("TOOL_MEM_LIMIT", raising=False)
    assert cr.own_memory_mb(m) == 3072
    monkeypatch.setenv("TOOL_MEM_LIMIT", "5g")
    assert cr.own_memory_mb(m) == 5120
    chosen["tool"] = "2g"
    cr.ensure_pull_compose(m)
    assert _written(tmp_path)["x-otodock-own-memory"]["mem_limit"] == "${TOOL_MEM_LIMIT:-3g}"
    assert cr.own_memory_mb(m) == 5120 and cr.effective_memory_mb(m) == 2048
    chosen["tool"] = ""
    cr.ensure_pull_compose(m)
    assert _written(tmp_path)["services"]["tool"]["mem_limit"] == "${TOOL_MEM_LIMIT:-3g}"


def test_a_tool_with_no_limit_of_its_own_reads_the_default(tmp_path, chosen, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_MCP_DEFAULT_MEM_LIMIT", "2g")
    m = _manifest(tmp_path, {"services": {"tool": {"image": "ghcr.io/otodock/tool:1"}}})
    assert cr.own_memory_mb(m) == 2048 and cr.effective_memory_mb(m) == 2048


def test_bare_metal_the_override_carries_the_choice(tmp_path, chosen, monkeypatch):
    monkeypatch.setattr(deployment, "current_mode", lambda: deployment.MANAGED_LOCAL)
    monkeypatch.setattr(cr, "_pin_subnet", lambda project, recorded: None)
    m = _manifest(tmp_path, {"services": {
        "tool": {"build": ".", "mem_limit": "3g", "mem_reservation": "4g"},
        "helper": {"image": "ghcr.io/otodock/helper:1"}}})
    plain = yaml.safe_load(cr.ensure_t1_override(m).read_text())["services"]
    assert "mem_limit" not in plain["tool"], "nothing chosen: the base's own limit"
    chosen["tool"] = "8g"
    limited = yaml.safe_load(cr.ensure_t1_override(m).read_text())["services"]
    assert (limited["tool"]["mem_limit"], limited["tool"]["memswap_limit"]) == ("8g", "8g")
    assert "mem_reservation" not in limited["tool"], "a reservation under the choice stays the base's"
    assert limited["helper"] == plain["helper"]
    chosen["tool"] = "2g"
    lowered = yaml.safe_load(cr.ensure_t1_override(m).read_text())["services"]["tool"]
    assert lowered["mem_reservation"] == "2g"
    chosen["tool"] = ""
    assert yaml.safe_load(cr.ensure_t1_override(m).read_text())["services"] == plain


@pytest.mark.parametrize("forced, expect", [
    (json.dumps({"*": "2g", "tool": "4g"}), {"tool": "4g", "other": "2g"}),
    (json.dumps({"tool": "4g"}), {"tool": "4g", "other": None}),
    (json.dumps({"*": "3g", "tool": "5g"}), {"tool": None, "other": None}),
    (json.dumps({"*": "2g", "tool": "5g"}), {"tool": None, "other": "2g"}),
    ("2g", {"tool": None, "other": None}),
    ("{not json", {"tool": None, "other": None}),
])
def test_a_forced_size_comes_first_and_a_wrong_one_is_dropped(chosen, monkeypatch, forced, expect):
    """A forced key is the hosting's alone: the admin's stored choice is not
    read beside it, and a form or a size it cannot read leaves every tool its
    own limit."""
    monkeypatch.setattr(config, "forced_settings", lambda: {cr.FORCED_MEMORY_KEY: forced})
    chosen["tool"] = chosen["other"] = "16g"
    got = {name: cr.memory_limit(SimpleNamespace(name=name)) for name in ("tool", "other")}
    assert got == expect


def _app(monkeypatch, *, managed=True, docker=True):
    from api.mcp import mcp_containers
    from auth.providers import UserContext, get_current_user
    from services.containers import lifecycle
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store
    manifest = SimpleNamespace(name="tool", server=SimpleNamespace(runtime="docker" if docker else "node"))
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: manifest)
    monkeypatch.setattr(lifecycle, "managed", lambda m: managed)
    saved: list = []
    monkeypatch.setattr(mcp_store, "set_mem_limit", lambda n, v: saved.append((n, v)))
    monkeypatch.setattr(lifecycle, "update_memory", lambda m: lifecycle.MEMORY_NOW)
    role = {"role": "admin"}

    async def _user():
        return UserContext(sub="u", email="u@test.com", name="U", role=role["role"], agents=[],
                           agent_roles={}, is_api_key=False)
    app = FastAPI()
    app.include_router(mcp_containers.router)
    app.dependency_overrides[get_current_user] = _user
    return TestClient(app), saved, role


def _put(client, limit):
    return client.put("/v1/admin/mcps/tool/docker/memory-limit", json={"limit": limit})


def test_the_admins_choice_is_saved_and_says_when_it_applies(chosen, monkeypatch):
    client, saved, role = _app(monkeypatch)
    r = _put(client, "4g")
    assert r.status_code == 200 and r.json()["message"] == "Saved. The tool has the new limit now."
    assert _put(client, "").status_code == 200
    assert _put(client, "3g").status_code == 422
    assert saved == [("tool", "4g"), ("tool", "")]
    role["role"] = "member"
    assert _put(client, "4g").status_code == 403 and len(saved) == 2


@pytest.mark.parametrize("why", ["forced", "hosted"])
def test_the_hosting_sets_the_memory_and_the_route_refuses(chosen, monkeypatch, why):
    from api.mcp import mcp_containers
    if why == "forced":
        monkeypatch.setattr(config, "forced_settings", lambda: {cr.FORCED_MEMORY_KEY: '{"*": "2g"}'})
    else:
        monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    client, saved, _role = _app(monkeypatch)
    r = _put(client, "4g")
    assert (r.status_code, r.json()["detail"]) == (403, mcp_containers.MEMORY_HOSTED)
    assert saved == []


def test_a_tool_the_platform_does_not_drive_is_refused(chosen, monkeypatch):
    client, saved, _role = _app(monkeypatch, managed=False)
    assert _put(client, "4g").status_code == 409
    client, saved, _role = _app(monkeypatch, docker=False)
    assert _put(client, "4g").status_code == 400
    assert saved == []


@pytest.fixture
def docker(monkeypatch):
    """Docker as a fake: ``compose ps -q`` names the running container, ``compose
    config`` answers the form's files merged with sizes in bytes, as compose
    does, and ``docker update`` ends with the code a test sets."""
    from services.containers import lifecycle
    from services.mcp import docker_manager as dm
    calls: list[tuple[list[str], dict]] = []
    answer = {"running": "c0ffee\n", "update": 0, "why": ""}

    def _bytes(svc: dict) -> dict:
        out = {k: str(cr.size_bytes(v)) if k in ("mem_limit", "memswap_limit", "mem_reservation") else v
               for k, v in svc.items()}
        limits = (out.get("deploy") or {}).get("resources", {}).get("limits", {})
        if "memory" in limits:
            limits["memory"] = str(cr.size_bytes(limits["memory"]))
        return out

    def _run(argv, **kw):
        argv = [str(a) for a in argv]
        calls.append((argv, dict(kw.get("env") or {})))
        if argv[:2] == ["docker", "update"]:
            return SimpleNamespace(returncode=answer["update"], stdout="", stderr=answer["why"])
        if "ps" in argv:
            return SimpleNamespace(returncode=0, stdout=answer["running"], stderr="")
        if "config" in argv:
            services: dict = {}
            for f in (Path(argv[i + 1]) for i, a in enumerate(argv) if a == "-f"):
                for name, svc in (yaml.safe_load(f.read_text()).get("services") or {}).items():
                    services.setdefault(name, {}).update(svc or {})
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"services": {n: _bytes(v) for n, v in services.items()}}), stderr="")
        raise AssertionError(f"not a call of the memory change: {argv}")
    monkeypatch.setattr(dm.subprocess, "run", _run)
    return SimpleNamespace(calls=calls, answer=answer, dm=dm, lc=lifecycle)


def _updates(docker) -> list[list[str]]:
    return [argv for argv, _env in docker.calls if argv[:2] == ["docker", "update"]]


def test_a_running_tool_takes_a_new_limit_at_once_with_no_restart(tmp_path, t2, chosen, docker):
    m = _manifest(tmp_path)
    chosen["tool"] = "6g"
    assert docker.lc.update_memory(m) == docker.lc.MEMORY_NOW
    six = str(6 * 1024 ** 3)
    assert _updates(docker) == [["docker", "update", "--memory", six, "--memory-swap", six,
                                 "--memory-reservation", str(4 * 1024 ** 3), "c0ffee"]]
    assert all(env.get("DOCKER_HOST") for _argv, env in docker.calls), "through the Docker door"
    assert not [a for a, _e in docker.calls if {"up", "restart", "stop", "rm", "start", "create"} & set(a)]
    assert _written(tmp_path)["services"]["tool"]["mem_limit"] == "6g", "the form carries it for later starts"
    chosen["tool"] = ""
    assert docker.lc.update_memory(m) == docker.lc.MEMORY_NOW
    three = str(3 * 1024 ** 3)
    assert _updates(docker)[-1][2:6] == ["--memory", three, "--memory-swap", three]


def test_a_tool_that_does_not_run_takes_it_at_its_start(tmp_path, t2, chosen, docker):
    docker.answer["running"] = ""
    chosen["tool"] = "8g"
    assert docker.lc.update_memory(_manifest(tmp_path)) == docker.lc.MEMORY_AT_START
    assert _updates(docker) == []
    assert _written(tmp_path)["services"]["tool"]["mem_limit"] == "8g"


def test_swap_follows_dockers_own_rule_and_no_limit_waits_for_a_start(tmp_path, t2, chosen, docker, monkeypatch):
    m = _manifest(tmp_path, {"services": {"tool": {"image": "ghcr.io/otodock/tool:1", "mem_limit": "1g"}}})
    assert docker.lc.update_memory(m) == docker.lc.MEMORY_NOW
    assert _updates(docker)[-1][2:6] == ["--memory", str(1024 ** 3), "--memory-swap", str(2 * 1024 ** 3)]
    monkeypatch.setattr(config, "OTODOCK_MCP_DEFAULT_MEM_LIMIT", "off")
    m = _manifest(tmp_path, {"services": {"tool": {"image": "ghcr.io/otodock/tool:1"}}})
    assert docker.lc.update_memory(m) == docker.lc.MEMORY_AT_RESTART
    assert len(_updates(docker)) == 1


@pytest.mark.parametrize("pending", [False, True], ids=["made from the form", "a change waits"])
def test_bare_metal_records_the_form_so_no_start_makes_it_again(tmp_path, chosen, docker, monkeypatch, pending):
    """A container made from the form before the change keeps running as it
    is: the next start finds no change. One that waited for a change of its
    form still is made again at its next start."""
    monkeypatch.setattr(deployment, "current_mode", lambda: deployment.MANAGED_LOCAL)
    monkeypatch.setattr(cr, "_pin_subnet", lambda project, recorded: None)
    m = _manifest(tmp_path, {"services": {"tool": {"build": ".", "mem_limit": "3g", "memswap_limit": "3g"}}})
    cr.ensure_t1_override(m)
    docker.dm._record_compose_hash(m)
    if pending:
        (tmp_path / "docker-compose.override.yml").write_text("services: {}\n")
    chosen["tool"] = "4g"
    assert docker.lc.update_memory(m) == docker.lc.MEMORY_NOW
    assert not [e for _a, e in docker.calls if e.get("DOCKER_HOST")]
    assert docker.dm._compose_drifted(m) is pending


def test_a_change_docker_refuses_is_not_saved(tmp_path, t2, chosen, docker, monkeypatch):
    """The route: the tool's lock held while it saves and Docker answers;
    Docker's refusal is said, and the earlier choice and its form come back."""
    from services.containers import lifecycle, state
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store
    m = _manifest(tmp_path)
    chosen["tool"] = "6g"
    cr.ensure_pull_compose(m)
    before = _written(tmp_path)
    held: list[bool] = []
    real = docker.lc.update_memory

    def _free() -> None:
        lock = state.of("tool").lock
        held.append(not lock.acquire(blocking=False))
        if not held[-1]:
            lock.release()

    def _update(manifest):
        other = threading.Thread(target=_free)
        other.start()
        other.join()
        return real(manifest)
    client, _saved, _role = _app(monkeypatch)
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: m)
    monkeypatch.setattr(lifecycle, "managed", lambda manifest: True)
    monkeypatch.setattr(mcp_store, "set_mem_limit", chosen.__setitem__)
    monkeypatch.setattr(lifecycle, "update_memory", _update)
    docker.answer.update(update=1, why="Error response from daemon: cannot update a paused container")
    r = _put(client, "2g")
    assert r.status_code == 502
    assert r.json()["detail"] == ("Docker did not change the tool's memory, so nothing was saved. "
                                  "Error response from daemon: cannot update a paused container")
    assert held == [True], "the tool's lock is held while Docker answers"
    assert chosen["tool"] == "6g" and _written(tmp_path) == before
    docker.answer.update(update=0, why="")
    r = _put(client, "2g")
    assert (r.status_code, r.json()["message"], chosen["tool"]) == (200, "Saved. The tool has the new limit now.", "2g")
    docker.answer["running"] = ""
    assert _put(client, "4g").json()["message"] == "Saved. The tool takes it when it starts."


def test_the_row_reads_the_choice_the_tools_own_and_the_hosting(tmp_path, chosen, monkeypatch, temp_db):
    from api.mcp import mcp_containers
    from services.containers import lifecycle
    from storage.mcp import mcp_store
    m = _manifest(tmp_path)
    monkeypatch.setattr(lifecycle, "managed", lambda manifest: True)
    mcp_store.ensure_mcp_state("tool", True)
    mcp_store.set_mem_limit("tool", "6g")
    assert mcp_store.get_mem_limits() == {"tool": "6g"}
    facts = mcp_containers.memory_facts({"tool": m})
    assert facts == {"tool": {"docker_mem_limit": "6g", "docker_mem_own": 3072, "docker_mem_forced": False}}
    mcp_store.delete_mcp_all_data("tool")
    assert mcp_store.get_mem_limits() == {}


def test_an_install_that_updates_keeps_each_tools_own_limit(temp_db):
    """The column comes in empty on a released install's database: every
    tool installed before keeps its own limit, and a second boot changes
    nothing."""
    from storage import pg, schema as pg_schema
    from storage.mcp import mcp_store
    from storage.pg import get_conn
    mcp_store.ensure_mcp_state("old-tool", True)
    pg.close_pool()
    try:
        with get_conn() as conn:
            conn.execute("ALTER TABLE mcp_state DROP COLUMN IF EXISTS mem_limit")
            conn.commit()
        for _ in range(2):
            pg.close_pool()
            with get_conn() as conn:
                pg_schema.init_schema(conn)
                pg_schema.run_migrations(conn)
                conn.commit()
        pg.close_pool()
        assert mcp_store.get_mem_limit("old-tool") == "" and mcp_store.get_mem_limits() == {}
        with get_conn() as conn:
            assert pg_schema.check_schema_drift(conn) == []
    finally:
        # The DROP and the ADD reordered the row's columns: the pools close.
        pg.close_pool(timeout=2.0)
