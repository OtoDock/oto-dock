"""Every door that saves a usable key or account calls the listing's arrival
door after its write (``services/mcp/tool_listing.credential_arrived``), in
the scope the saved record serves: a manager's account added to the agent and
an admin's instance or shared key in the agent's, a person's own key and
account in that person's. A refused save calls nothing. The arrival itself
is ``test_tool_listing.py``'s.

The routes run through the GitHub account rig
(``tests/auth/test_github_app_connect.py``): the person connects ``alice``,
manages the agent, and the tool is on it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services.mcp import mcp_registry, tool_listing
from tests.auth.test_github_app_connect import (  # noqa: F401 (fixtures)
    MCP,
    _connect,
    pem,
    person,
    rig,
)
from tests.auth.test_github_app_service_binding import (  # noqa: F401 (fixtures)
    AGENT,
    _add_svc,
    bound,
)
from tests.auth.test_github_reach_binding import (  # noqa: F401 (fixtures)
    _own_put,
    mine,
    narrow,
)


@pytest.fixture
def heard(monkeypatch):
    """The arrivals the doors raise, in order."""
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(tool_listing, "credential_arrived", lambda mcp, **kw: calls.append((mcp, kw)), raising=False)
    return calls


def test_a_connected_account_arrives_for_its_person(heard, mine):  # noqa: F811
    """Every connect writes its account inside ``signin_label``: its end is
    the one door for them all."""
    assert (MCP, {"person": mine.sub}) in heard


def test_the_persons_own_binding_set_and_default_arrive_for_that_agent(heard, mine):  # noqa: F811
    heard.clear()
    resp = _own_put(mine)
    assert resp.status_code == 200, resp.text
    assert heard == [(MCP, {"agents": (AGENT,), "person": mine.sub})]
    heard.clear()
    route = f"/v1/users/me/integrations/{MCP}/agent-accounts"
    resp = mine.client.put(route, json={"agent_name": AGENT, "account_label": "alice"})
    assert resp.status_code == 200, resp.text
    resp = mine.client.put(f"{route}/{AGENT}/default", json={"account_label": "alice"})
    assert resp.status_code == 200, resp.text
    assert heard == [(MCP, {"agents": (AGENT,), "person": mine.sub})] * 2
    heard.clear()
    resp = mine.client.put(f"/v1/users/me/integrations/{MCP}/default-account", json={"account_label": "alice"})
    assert resp.status_code == 200, resp.text
    assert heard == [(MCP, {"person": mine.sub})]


def test_a_refused_save_raises_no_arrival(heard, mine):  # noqa: F811
    heard.clear()
    resp = _own_put(mine, account_label="nobody")
    assert resp.status_code == 404
    resp = mine.client.put(f"/v1/users/me/integrations/{MCP}/default-account", json={"account_label": "nobody"})
    assert resp.status_code == 404
    assert heard == []


def test_a_managers_account_added_to_the_agent_arrives_in_the_agents_scope(heard, bound):  # noqa: F811
    heard.clear()
    resp = _add_svc(bound)
    assert resp.status_code == 200, resp.text
    resp = bound.client.put(f"/v1/agents/{AGENT}/mcps/{MCP}/service-accounts/default",
                            json={"account_label": "alice"})
    assert resp.status_code == 200, resp.text
    assert heard == [(MCP, {"agents": (AGENT,)})] * 2


def _admin():
    from auth.providers import UserContext
    return UserContext(sub="user-admin", email="a@x", name="A", role="admin")


@pytest.mark.asyncio
async def test_an_admins_instance_arrives_on_the_agents_it_serves(heard, monkeypatch, temp_db):
    """An instance names its agents, or serves every agent that has the
    tool: the listing runs on one of those. One saved for no agent serves
    none, so it lists nowhere."""
    from api.mcp import mcps as mcps_api
    from services.mcp.mcp_manifest_types import InstanceConfig, InstanceFieldDef
    from storage.mcp import mcp_store
    manifest = SimpleNamespace(instances=InstanceConfig(delivery="env", fields=[
        InstanceFieldDef(key="URL", label="u"), InstanceFieldDef(key="TOKEN", label="t", secret=True)]))
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: manifest)
    monkeypatch.setattr(mcp_store, "upsert_mcp_instance", lambda name, data: 7)
    monkeypatch.setattr(mcp_store, "get_mcp_instances", lambda name: [{
        "id": 7, "mcp_name": "prom", "field_values": {"URL": "u", "TOKEN": "t"}, "managed_by": "admin",
        "agents": ["a1"], "assigned_to_all": False, "hosted_mode": ""}])
    monkeypatch.setattr(mcp_store, "update_mcp_instance_by_id", lambda *a, **k: True)

    async def nothing(*a, **k):
        return []
    monkeypatch.setattr(mcps_api, "_retry_install_failed_for_instance", nothing)
    monkeypatch.setattr(mcps_api, "_refresh_container_after_instance_change", nothing)
    from services.remote import tools_ahead
    monkeypatch.setattr(tools_ahead, "after_tool_change", lambda *a, **k: None)
    body = mcps_api.McpInstanceRequest(instance_name="home", field_values={"URL": "u", "TOKEN": "t"},
                                       agents=["a1", "a2"], assigned_to_all=False)
    await mcps_api.create_mcp_instance("prom", body, user=_admin())
    everyone = mcps_api.McpInstanceRequest(instance_name="home", field_values={"URL": "u", "TOKEN": ""},
                                           agents=[], assigned_to_all=True)
    await mcps_api.update_mcp_instance("prom", 7, everyone, user=_admin())
    nobody = mcps_api.McpInstanceRequest(instance_name="home", field_values={"URL": "u", "TOKEN": ""},
                                         agents=[], assigned_to_all=False)
    await mcps_api.update_mcp_instance("prom", 7, nobody, user=_admin())
    await mcps_api.create_mcp_instance("prom", nobody, user=_admin())
    assert heard == [("prom", {"agents": ("a1", "a2")}), ("prom", {"agents": ()})]


@pytest.mark.asyncio
async def test_an_admins_shared_key_arrives_and_an_app_bundle_does_not(heard, monkeypatch, temp_db):
    from api.mcp import credentials as credentials_api
    from storage.identity import credential_store
    monkeypatch.setattr(credential_store, "set_infra_credentials", lambda name, creds: None)
    schemas = {"espo": {"type": "infra", "fields": []}}
    monkeypatch.setattr(credentials_api, "_get_cred_schema", schemas.get)
    monkeypatch.setattr(credentials_api, "_is_app_credential", lambda name: name == "gh-app-bundle")
    monkeypatch.setattr(credentials_api, "_verified_app_bundle", lambda name, creds: (creds, ""))
    body = credentials_api.SetCredentialRequest(credentials={"ESPO_KEY": "k"})
    await credentials_api.set_infra_integration("espo", body, user=_admin())
    await credentials_api.set_infra_integration("gh-app-bundle", body, user=_admin())
    assert heard == [("espo", {})]


@pytest.mark.asyncio
async def test_a_persons_own_key_arrives_in_their_scope(heard, monkeypatch, temp_db):
    from api.mcp import credentials as credentials_api
    from auth.providers import UserContext
    from storage.identity import credential_store
    monkeypatch.setattr(credentials_api, "_get_cred_schema", lambda name: {
        "type": "per_user", "fields": [{"key": "LEDGER_KEY", "input_type": "password"}]})
    monkeypatch.setattr(credential_store, "get_user_credentials", lambda *a: {})
    monkeypatch.setattr(credential_store, "set_user_credentials", lambda *a, **kw: None)
    monkeypatch.setattr(credentials_api, "_check_new_label", lambda label: None)
    body = credentials_api.SetCredentialRequest(credentials={"LEDGER_KEY": "k-1"})
    alice = UserContext(sub="sub-alice", email="al@x", name="Al", role="member")
    await credentials_api.set_my_integration("ledger-mcp", body, user=alice)
    assert heard == [("ledger-mcp", {"person": "sub-alice"})]


def test_a_failed_connect_raises_no_arrival(heard, monkeypatch, temp_db):
    """``signin_label``'s end is the door only when its block ends without
    an error: an account that was not written arrives nowhere."""
    from services.oauth import oauth_account_store
    monkeypatch.setattr(oauth_account_store, "_pick_label", lambda **kw: "acct")
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: SimpleNamespace(name=name))

    async def main():
        with pytest.raises(RuntimeError):
            async with oauth_account_store.signin_label(
                    user_sub="sub-1", provider_id="p", mcp_name="ledger-mcp", hint="", own_label="",
                    userinfo=None, identity="", issued=""):
                raise RuntimeError("the token exchange failed")
        async with oauth_account_store.signin_label(
                user_sub="sub-1", provider_id="p", mcp_name="ledger-mcp", hint="", own_label="",
                userinfo=None, identity="", issued=""):
            pass
    asyncio.run(main())
    assert heard == [("ledger-mcp", {"person": "sub-1"})]
