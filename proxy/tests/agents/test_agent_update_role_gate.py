"""Per-agent manager vs platform role on agent-configuration endpoints.

The two role axes are independent: a platform member who MANAGES an agent may
configure it; a platform creator who is only a viewer of someone else's agent
may not. Regression tests: a platform-member + agent-manager got 403 on every
Configuration-tab save (PATCH /v1/agents/{name}) and on the memory master-flag
read the tab performs on load.

Run: cd proxy && venv/bin/pytest tests/agents/test_agent_update_role_gate.py -v
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

# Platform roles per conftest._seed_users
ADMIN = "user-admin"      # admin
CREATOR = "user-manager"  # creator
MEMBER = "user-viewer"    # member

SLUG = "cfg-demo"


@pytest.fixture
def client(temp_db):
    from app import app
    return TestClient(app)


@pytest.fixture
def agent(temp_db):
    from storage.agents import agent_store
    agent_store.create_agent(SLUG, "Cfg Demo", created_by=ADMIN)
    return SLUG


def _cookie(sub: str, email: str, role: str) -> dict[str, str]:
    from auth.providers import create_session_jwt
    return {"Cookie": f"session={create_session_jwt(sub, email, 'T User', role)}"}


def _assign(sub: str, agent_role: str) -> None:
    from storage import database as task_store
    task_store.set_user_agents(sub, [SLUG], ADMIN, agent_roles={SLUG: agent_role})


class TestUpdateAgentRoleGate:
    def test_member_manager_can_update(self, client, agent):
        _assign(MEMBER, "manager")
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"description": "updated by manager"},
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 200

    def test_member_viewer_denied(self, client, agent):
        _assign(MEMBER, "viewer")
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"description": "nope"},
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 403

    def test_member_without_assignment_denied(self, client, agent):
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"description": "nope"},
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 403

    def test_a_name_that_is_not_there_reads_as_one_the_person_does_not_manage(self, client, agent):
        _assign(MEMBER, "viewer")
        cookie = _cookie(MEMBER, "viewer@test.com", "member")
        said = client.patch(f"/v1/agents/{SLUG}", json={"description": "x"}, headers=cookie)
        none = client.patch("/v1/agents/no-such-agent", json={"description": "x"}, headers=cookie)
        assert (none.status_code, none.json()) == (said.status_code, said.json()) and said.status_code == 403
        admin = client.patch("/v1/agents/no-such-agent", json={"description": "x"},
                             headers=_cookie(ADMIN, "admin@test.com", "admin"))
        assert admin.status_code == 404

    def test_creator_viewer_of_foreign_agent_denied(self, client, agent):
        # The original reason update_agent checks the per-agent role: platform
        # creator-tier must not grant write on someone else's agent.
        _assign(CREATOR, "viewer")
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"description": "nope"},
            headers=_cookie(CREATOR, "manager@test.com", "creator"),
        )
        assert r.status_code == 403

    def test_admin_without_assignment_can_update(self, client, agent):
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"description": "updated by admin"},
            headers=_cookie(ADMIN, "admin@test.com", "admin"),
        )
        assert r.status_code == 200

    def test_member_manager_cannot_set_admin_only(self, client, agent):
        _assign(MEMBER, "manager")
        r = client.patch(
            f"/v1/agents/{SLUG}",
            json={"admin_only": True},
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 403


class TestAgentMemorySettingsRoleGate:
    def test_member_manager_reads_toggles_with_master(self, client, agent):
        _assign(MEMBER, "manager")
        r = client.get(
            f"/v1/internal/memory/agent-settings/{SLUG}",
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body["user_memory_enabled"], bool)
        assert isinstance(body["master"]["user_memory_enabled"], bool)
        assert isinstance(body["master"]["agent_memory_enabled"], bool)

    def test_member_viewer_denied(self, client, agent):
        _assign(MEMBER, "viewer")
        r = client.get(
            f"/v1/internal/memory/agent-settings/{SLUG}",
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 403

    def test_platform_settings_stay_admin_only(self, client, agent):
        # Managers never need this endpoint anymore — it remains admin-only.
        _assign(MEMBER, "manager")
        r = client.get(
            "/v1/internal/memory/settings",
            headers=_cookie(MEMBER, "viewer@test.com", "member"),
        )
        assert r.status_code == 403


# --- what a session's pass may send (auth/external_endpoints.ROUTE_FIELDS) -------


def _session(sub: str, sid: str) -> dict[str, str]:
    from tests.conftest import live_session_token
    return {"Authorization": f"Bearer {live_session_token(sid, SLUG, sub)}"}


_ROUTE = "/v1/agents/{}"
# Calls on a dict that read it and change nothing.
_READS = frozenset({"get", "items", "keys", "values", "copy"})


def _path_of(node) -> str | None:
    """The path a call names, its f-string's fields as ``{}``; None when
    the walk cannot read it."""
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def _literal_keys(node) -> set[str] | None:
    """The keys of a dict literal, None when one is not a literal string
    (a ``**`` spread, a name, an expression)."""
    import ast
    keys = [k.value if isinstance(k, ast.Constant) and isinstance(k.value, str) else None for k in node.keys]
    return None if None in keys else set(keys)


def _name_keys(fn, name: str, call) -> set[str] | None:
    """The keys the dict ``name`` holds in ``fn``: set by dict literals and
    by assignments to a literal key, read by ``call`` alone. None when the
    walk cannot read it (another binding, a change through a method, a
    computed key, the name handed to another call)."""
    import ast
    keys: set[str] = set()
    bound = False
    for node in ast.walk(fn):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                if isinstance(target, ast.Name) and target.id == name:
                    found = _literal_keys(node.value) if isinstance(node.value, ast.Dict) else None
                    if found is None:
                        return None
                    keys |= found
                    bound = True
                elif (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                      and target.value.id == name):
                    if not (isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str)):
                        return None
                    keys.add(target.slice.value)
        elif isinstance(node, ast.AugAssign) and getattr(node.target, "id", "") == name:
            return None
        elif isinstance(node, ast.Call) and node is not call:
            func = node.func
            if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == name
                    and func.attr not in _READS):
                return None
            handed = list(node.args) + [k.value for k in node.keywords]
            if any(isinstance(a, ast.Name) and a.id == name for a in handed):
                return None
    return keys if bound else None


def _tool_fields(sources: list[str]) -> tuple[dict[str, set[str]], list[str]]:
    """Per field, the tools whose own source sends it in the body of
    ``PATCH /v1/agents/{AGENT_NAME}``, and each call to that route the walk
    cannot read: a body built by a call, a ``**`` spread, a key that is not
    a literal, a dict changed through a method or handed elsewhere, a
    ``**`` of keyword arguments, a path or a method it cannot read, a call
    outside a ``_tool_*`` function. The route refuses a field its map does
    not hold, so a call the walk cannot read fails the test."""
    import ast
    out: dict[str, set[str]] = {}
    unread: list[str] = []
    for source in sources:
        tree = ast.parse(source)
        for fn in [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Call) and len(node.args) >= 2):
                    continue
                method, path = node.args[0], _path_of(node.args[1])
                is_patch = isinstance(method, ast.Constant) and method.value == "PATCH"
                if not ((is_patch and path in (_ROUTE, None))
                        or (path == _ROUTE and not isinstance(method, ast.Constant))):
                    continue
                where = f"{fn.name}:{node.lineno}"
                if path is None or not is_patch or not fn.name.startswith("_tool_"):
                    unread.append(where)
                    continue
                if any(k.arg is None for k in node.keywords):
                    unread.append(where)
                    continue
                body = next((k.value for k in node.keywords if k.arg == "json"), None)
                if isinstance(body, ast.Dict):
                    keys = _literal_keys(body)
                elif isinstance(body, ast.Name):
                    keys = _name_keys(fn, body.id, node)
                else:
                    keys = None
                if keys is None:
                    unread.append(where)
                    continue
                for key in keys:
                    out.setdefault(key, set()).add(fn.name.removeprefix("_tool_"))
    return out, unread


def _agent_config_sources() -> list[str]:
    from tests._paths import REPO_ROOT
    return [p.read_text() for p in sorted((REPO_ROOT / "mcps/custom/agent-config-mcp").glob("*.py"))]


def test_the_field_map_is_what_the_tools_send():
    from auth.external_endpoints import ROUTE_FIELDS
    (_pattern, _methods, fields), = ROUTE_FIELDS
    sent, unread = _tool_fields(_agent_config_sources())
    assert unread == []
    assert {k: {f for _s, f in v} for k, v in fields.items()} == sent


_SEND = 'await _request("PATCH", f"/v1/agents/{AGENT_NAME}", '
_UNREAD_BODIES = [
    f'async def _tool_a(c):\n    base = {{"color": c}}\n    {_SEND}json={{**base, "description": c}})\n',
    f'async def _tool_a(c):\n    {_SEND}json=dict(color=c))\n',
    f'async def _tool_a(c):\n    {_SEND}json=_body(c))\n',
    f'async def _tool_a(c, k):\n    {_SEND}json={{k: c}})\n',
    f'async def _tool_a(c):\n    body = {{"color": c}}\n    body.update(description=c)\n    {_SEND}json=body)\n',
    f'async def _tool_a(c):\n    body = {{"color": c}}\n    _fill(body)\n    {_SEND}json=body)\n',
    f'async def _tool_a(c, k):\n    body = {{"color": c}}\n    body[k] = c\n    {_SEND}json=body)\n',
    f'async def _tool_a(c):\n    body = _body(c)\n    {_SEND}json=body)\n',
    f'async def _tool_a(c, kw):\n    {_SEND}**kw)\n',
    'async def _tool_a(c, path):\n    await _request("PATCH", path, json={"color": c})\n',
    'async def _tool_a(c, verb):\n    await _request(verb, f"/v1/agents/{AGENT_NAME}", json={"color": c})\n',
    f'async def _send(c):\n    {_SEND}json={{"color": c}})\n',
]


@pytest.mark.parametrize("source", _UNREAD_BODIES)
def test_the_walk_fails_on_a_call_whose_body_it_cannot_read(source):
    assert _tool_fields([source])[1] != []


def test_the_walk_reads_a_literal_body_and_a_dict_set_by_literal_keys():
    source = (f'async def _tool_a(c):\n    body = {{"color": c}}\n    body["description"] = c\n    {_SEND}json=body)\n'
              f'async def _tool_b(c):\n    {_SEND}json={{"display_name": c}})\n')
    assert _tool_fields([source]) == ({"color": {"a"}, "description": {"a"}, "display_name": {"b"}}, [])


def test_the_routes_tools_row_is_built_from_its_field_map():
    """One list: the ``ROUTE_TOOLS`` row of a route several settings share
    holds the tools its field map names, and no row of the list names that
    route and method by hand."""
    import ast
    import pathlib

    from auth import external_endpoints as ee
    for pattern, methods, fields in ee.ROUTE_FIELDS:
        rows = [tools for p, m, tools in ee.ROUTE_TOOLS if p.pattern == pattern.pattern and m & methods]
        assert rows == [tuple(dict.fromkeys(t for tools in fields.values() for t in tools))]
    tree = ast.parse(pathlib.Path(ee.__file__).read_text())

    def rows_of(name: str) -> set[tuple[str, str]]:
        found = set()
        for node in tree.body:
            if (isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.List)
                    and name in [t.id for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                                 if isinstance(t, ast.Name)]):
                for row in [e for e in node.value.elts if isinstance(e, ast.Tuple)]:
                    first = row.elts[0].args[0] if isinstance(row.elts[0], ast.Call) else row.elts[0]
                    found.add((ast.unparse(first), ast.unparse(row.elts[1])))
        return found
    field_routes = rows_of("_FIELD_ROWS") | rows_of("ROUTE_FIELDS")
    assert field_routes
    assert not field_routes & rows_of("_ROUTE_TOOL_ROWS")


class TestSessionFields:
    def test_a_field_no_tool_sends_is_refused_to_a_session(self, client, agent):
        from auth.external_endpoints import FIELD_REFUSED
        _assign(CREATOR, "manager")
        for body in ({"admin_only": False}, {"execution_target": "sandbox"}, {"history_retention_days": 0},
                     {"team_account": True}, {"default_effort": "high"}):
            r = client.patch(f"/v1/agents/{SLUG}", json=body, headers=_session(CREATOR, "sid-fields"))
            assert r.status_code == 403 and r.json()["detail"] == FIELD_REFUSED, (body, r.text)
        assert FIELD_REFUSED == "A session cannot change this setting. A person changes it in the agent's settings."

    def test_the_departments_keys_are_a_persons_own_act(self, client, agent):
        from auth.external_endpoints import PERSON_ROUTES_DETAIL
        r = client.patch(f"/v1/agents/{SLUG}", json={"department_id": "", "department_level_id": ""},
                         headers=_session(ADMIN, "sid-dept"))
        assert r.status_code == 403 and r.json()["detail"] == PERSON_ROUTES_DETAIL

    def test_a_field_a_tool_sends_passes(self, client, agent):
        _assign(CREATOR, "manager")
        r = client.patch(f"/v1/agents/{SLUG}", json={"color": "#112233"}, headers=_session(CREATOR, "sid-color"))
        assert r.status_code == 200, r.text

    def test_under_a_limit_only_an_allowed_tools_field_passes(self, client, agent, monkeypatch):
        from auth.external_endpoints import session_route_refusal
        from services.mcp import tool_limits

        class Ctx:
            tool_limits = (("agent-config-mcp", ("update_color",)),)

        monkeypatch.setattr(tool_limits, "route_refusal",
                            lambda pairs, tools: "" if any(f == "update_color" for _s, f in tools) else "limited")
        path = f"/v1/agents/{SLUG}"
        assert session_route_refusal("PATCH", path, Ctx(), words=["color"]) == ""
        assert session_route_refusal("PATCH", path, Ctx(), words=["color", "default_scope"]) == "limited"
        # The first wall, before the body: the route stays open while one tool is allowed.
        assert session_route_refusal("PATCH", path, Ctx()) == ""

    def test_a_limited_sessions_request_is_judged_field_by_field_on_the_route(self, client, agent):
        """A session whose limit allows only ``update_color``: the route
        takes its colour and refuses its default scope with the limit's
        own sentence."""
        from auth.security_context import SecurityContext
        from core.session import session_state
        from services.mcp import tool_limits
        _assign(CREATOR, "manager")
        sid = "sid-limit-color"
        limits = (("agent-config-mcp", ("update_color",)),)
        session_state.register_session_state(sid, "dontAsk", SecurityContext(
            role="manager", username="manager", agent=SLUG, is_admin_agent=False,
            session_scope="user", tool_limits=limits))
        try:
            headers = _session(CREATOR, sid)
            r = client.patch(f"/v1/agents/{SLUG}", json={"color": "#112233"}, headers=headers)
            assert r.status_code == 200, r.text
            r = client.patch(f"/v1/agents/{SLUG}", json={"default_scope": "agent"}, headers=headers)
            assert r.status_code == 403, r.text
            assert r.json()["detail"] == tool_limits.refusal(limits, "agent-config-mcp", "update_default_scope")
        finally:
            session_state.cleanup_session_permission_state(sid)

    def test_a_persons_sign_in_is_not_judged_by_fields(self, client, agent):
        r = client.patch(f"/v1/agents/{SLUG}", json={"history_retention_days": 0},
                         headers=_cookie(ADMIN, "admin@test.com", "admin"))
        assert r.status_code == 200, r.text
