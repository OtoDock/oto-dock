"""A vendor account that goes for good (``services/oauth/account_release``):
the revoke, with the access token when there is no refresh token; a
person's deletion revoking, deleting and unbinding every account; a tool's
removal ending its people's sign-ins and keeping none that lands meanwhile;
and the paths that only lend an account never unbinding it."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import config
from services.billing import relay_client
from services.mcp import mcp_registry
from services.oauth import account_release, github_apps
from services.webhooks import relay_events
from storage import database as task_store
from storage.identity import credential_store


class _Provider:
    def __init__(self):
        self.revoked: list[str] = []

    async def revoke(self, *, token, client_id, client_secret):
        self.revoked.append(token)
        return True


@pytest.fixture
def vendor(monkeypatch):
    provider = _Provider()
    monkeypatch.setattr(account_release, "get_provider", lambda pid: provider)
    relayed: list[tuple[str, str]] = []

    async def oauth_revoke(*, provider_id, token):
        relayed.append((provider_id, token))
    monkeypatch.setattr(relay_client, "oauth_revoke", oauth_revoke)
    return SimpleNamespace(provider=provider, relayed=relayed)


def _manifest(provider_id):
    return SimpleNamespace(name=f"{provider_id}-mcp", credentials=SimpleNamespace(
        oauth={"provider_id": provider_id}, webhooks={}))


def test_a_hosted_account_without_a_refresh_token_revokes_its_access_token(vendor):
    data = {"access_token": "xoxp-1", "extra": {"via_relay": True}}
    assert asyncio.run(account_release.revoke_account("slack", data, _manifest("slack"))) is True
    assert vendor.relayed == [("slack", "xoxp-1")]


def test_the_refresh_token_is_revoked_first(vendor):
    data = {"access_token": "a", "refresh_token": "r", "extra": {"via_relay": True}}
    asyncio.run(account_release.revoke_account("zoom", data, _manifest("zoom")))
    assert vendor.relayed == [("zoom", "r")]


def test_a_self_managed_account_revokes_with_its_client(vendor):
    data = {"access_token": "a", "client_id": "c", "client_secret": "s", "extra": {}}
    assert asyncio.run(account_release.revoke_account("slack", data, _manifest("slack"))) is True
    assert vendor.provider.revoked == ["a"]


def test_a_personal_access_token_is_never_revoked(vendor):
    data = {"access_token": "ghp_x", "token": "ghp_x", "extra": {"flow": "personal_access_token"}}
    assert asyncio.run(account_release.revoke_account("github", data, _manifest("github"))) is False
    assert vendor.provider.revoked == [] and vendor.relayed == []


def test_a_failed_revoke_reads_as_not_revoked(vendor, monkeypatch):
    async def refused(**kw):
        raise relay_client.RelayError("invalid_grant")
    monkeypatch.setattr(relay_client, "oauth_revoke", refused)
    data = {"refresh_token": "r", "extra": {"via_relay": True}}
    assert asyncio.run(account_release.revoke_account("github", data, _manifest("github"))) is False


def test_a_deleted_person_releases_every_account(vendor, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "alice")
    manifests = {"slack-mcp": _manifest("slack"), "github-mcp": _manifest("github"),
                 "notes-mcp": SimpleNamespace(name="notes-mcp", credentials=SimpleNamespace(oauth={}, webhooks={}))}
    monkeypatch.setattr(mcp_registry, "get_manifest", manifests.get)
    monkeypatch.setattr(mcp_registry, "get_mcps_by_provider", lambda p: [manifests["github-mcp"]])
    github_meta = {"kind": "github_app", "hosted": True, "user_id": 7}
    monkeypatch.setattr(credential_store, "list_all_user_accounts", lambda sub: [
        {"mcp_name": "slack-mcp", "account_label": "work", "meta": {}},
        {"mcp_name": "github-mcp", "account_label": "gh", "meta": github_meta},
        {"mcp_name": "notes-mcp", "account_label": "n", "meta": {}},
    ])
    monkeypatch.setattr(credential_store, "accounts_by_github_user", lambda names, uid: [
        {"user_sub": "alice-sub", "mcp_name": "github-mcp", "account_label": "gh"},
        {"user_sub": "bob-sub", "mcp_name": "github-mcp", "account_label": "bobs"},
    ])
    relisted: list[str] = []
    monkeypatch.setattr(github_apps, "relist_at_relay", lambda sub, mcp, label: relisted.append(sub))
    unbound: list[tuple[str, bool]] = []

    async def unbind(provider_id, token_data, *, revoked, leaving_user_sub=""):
        assert leaving_user_sub == "alice-sub"
        unbound.append((provider_id, revoked))
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    for provider_id, label, data in (
        ("slack", "work", {"access_token": "xoxp", "extra": {"via_relay": True}}),
        ("github", "gh", {"access_token": "ghu", "refresh_token": "ghr",
                          "extra": {"via_relay": True, "app_kind": "github_app"}}),
    ):
        d = tmp_path / f"{provider_id}-tokens" / "alice"
        d.mkdir(parents=True)
        (d / f"{label}.json").write_text(json.dumps(data))

    providers = asyncio.run(account_release.release_user_accounts("alice-sub"))
    assert providers == {"github"}
    assert sorted(vendor.relayed) == [("github", "ghr"), ("slack", "xoxp")]
    assert not (tmp_path / "slack-tokens" / "alice" / "work.json").exists()
    assert not (tmp_path / "github-tokens" / "alice" / "gh.json").exists()
    assert sorted(unbound) == [("github", True), ("slack", True)]
    assert relisted == ["bob-sub"]


def _shared_login_rig(monkeypatch, tmp_path, *, bob_shares: bool):
    """alice is deleted; bob, another person, may hold the same Google login."""
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "alice")
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: _manifest("google"))
    monkeypatch.setattr(credential_store, "list_all_user_accounts", lambda sub: [
        {"mcp_name": "workspace-mcp", "account_label": "office", "meta": {}}])

    async def unbind(*a, **kw):
        return None
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    login = {"access_token": "ya29", "refresh_token": "1//r", "account_id": "office@example.com",
             "client_id": "c", "client_secret": "s", "extra": {}}
    base = tmp_path / "google-tokens"
    for user, data in (("alice", login),
                       ("bob", {**login, "account_id": "office@example.com" if bob_shares else "bob@example.com"})):
        (base / user).mkdir(parents=True)
        (base / user / "office.json").write_text(json.dumps(data))
    return base


def test_a_shared_login_is_not_revoked_when_one_holder_is_deleted(vendor, monkeypatch, tmp_path):
    """Revoking ends the vendor's grant behind the login: the other person's
    connection would stop at its next refresh, with no warning."""
    base = _shared_login_rig(monkeypatch, tmp_path, bob_shares=True)
    asyncio.run(account_release.release_user_accounts("alice-sub"))
    assert vendor.provider.revoked == [] and vendor.relayed == []
    assert not (base / "alice" / "office.json").exists()
    assert (base / "bob" / "office.json").exists()


def test_a_login_nobody_else_holds_is_revoked(vendor, monkeypatch, tmp_path):
    base = _shared_login_rig(monkeypatch, tmp_path, bob_shares=False)
    asyncio.run(account_release.release_user_accounts("alice-sub"))
    assert vendor.provider.revoked == ["1//r"]
    assert not (base / "alice" / "office.json").exists() and (base / "bob" / "office.json").exists()


def test_a_disconnect_skips_the_revoke_of_a_login_held_elsewhere(vendor, monkeypatch, tmp_path):
    base = _shared_login_rig(monkeypatch, tmp_path, bob_shares=True)
    own = base / "alice" / "office.json"
    data = json.loads(own.read_text())
    assert asyncio.run(account_release.revoke_account("google", data, _manifest("google"), path=own)) is False
    (base / "bob" / "office.json").unlink()
    assert asyncio.run(account_release.revoke_account("google", data, _manifest("google"), path=own)) is True
    assert vendor.provider.revoked == ["1//r"]


def test_a_github_app_token_is_revoked_even_when_the_person_holds_another(vendor, monkeypatch, tmp_path):
    """Its revoke ends that one token; the relay's unbind of the person is
    followed by the re-list of their other accounts."""
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    data = {"access_token": "ghu_1", "refresh_token": "ghr_1", "account_id": "1",
            "extra": {"via_relay": True, "app_kind": "github_app"}}
    base = tmp_path / "github-tokens"
    for user in ("alice", "work"):
        (base / user).mkdir(parents=True)
        (base / user / "gh.json").write_text(json.dumps(data))
    own = base / "alice" / "gh.json"
    assert asyncio.run(account_release.revoke_account("github", data, _manifest("github"), path=own)) is True
    assert vendor.relayed == [("github", "ghr_1")]


def _registered(resource="https://mcp.vendor-r57.example/mcp"):
    """A registered client's file: its revoke endpoint on another host than
    the resource its connect asked."""
    return {"refresh_token": "r", "client_id": "cid", "extra": {
        "flow": "mcp_authorization", "issuer": "https://auth.other-r57.example", "resource": resource,
        "revocation_endpoint": "https://auth.other-r57.example/revoke", "token_endpoint_auth_method": "none"}}


@pytest.fixture
def issuer_revokes(monkeypatch):
    from services.oauth import mcp_authorization
    sent: list[tuple[str, str]] = []

    async def revoke(endpoint, *, issuer, token, method, client_id, client_secret):
        sent.append((endpoint, token))
        return True
    monkeypatch.setattr(mcp_authorization, "revoke", revoke)
    return sent


def test_a_registered_clients_revoke_waits_for_the_address_it_was_connected_for(issuer_revokes):
    from storage.identity import bearer_allowlist
    bearer_allowlist.add_allowed("vendor-r57", "auth.other-r57.example", "test")
    m = _manifest("vendor-r57")
    assert asyncio.run(account_release.revoke_account("vendor-r57", _registered(), m)) is False
    assert asyncio.run(account_release.revoke_account("vendor-r57", _registered(resource=""), m)) is False
    assert issuer_revokes == []
    bearer_allowlist.add_allowed("vendor-r57", "mcp.vendor-r57.example", "test")
    assert asyncio.run(account_release.revoke_account("vendor-r57", _registered(), m)) is True
    assert issuer_revokes == [("https://auth.other-r57.example/revoke", "r")]


@pytest.mark.asyncio
async def test_a_registered_clients_revoke_asks_the_list_off_the_loop(issuer_revokes, loop_db_guard):
    from storage.identity import bearer_allowlist
    from storage.pg import run_db
    await run_db(bearer_allowlist.add_allowed, "vendor-r57", "mcp.vendor-r57.example", "test")
    with loop_db_guard.active():
        sent = await account_release.revoke_account("vendor-r57", _registered(), _manifest("vendor-r57"))
    assert sent is True
    assert issuer_revokes == [("https://auth.other-r57.example/revoke", "r")]


def test_a_deleted_persons_account_off_the_list_goes_without_a_revoke(issuer_revokes, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "alice")
    monkeypatch.setattr(mcp_registry, "get_manifest", {"vendor-r57-mcp": _manifest("vendor-r57")}.get)
    monkeypatch.setattr(credential_store, "list_all_user_accounts",
                        lambda sub: [{"mcp_name": "vendor-r57-mcp", "account_label": "ws", "meta": {}}])
    unbound: list[bool] = []

    async def unbind(provider_id, token_data, *, revoked, leaving_user_sub=""):
        unbound.append(revoked)
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    d = tmp_path / "vendor-r57-tokens" / "alice"
    d.mkdir(parents=True)
    (d / "ws.json").write_text(json.dumps(_registered()))
    asyncio.run(account_release.release_user_accounts("alice-sub"))
    assert issuer_revokes == [] and unbound == [False]
    assert not (d / "ws.json").exists()


def test_a_person_without_a_username_releases_nothing(vendor, monkeypatch):
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "")
    monkeypatch.setattr(credential_store, "list_all_user_accounts",
                        lambda sub: pytest.fail("no accounts read without a username"))
    assert asyncio.run(account_release.release_user_accounts("x")) == set()


def test_the_disconnect_unbinds_after_the_file_and_the_rows_go(monkeypatch, tmp_path):
    """Revoke, the subscriptions, the file, the rows, then the relay's
    route: the sharing check reads the files without this one."""
    from api.auth import oauth as oauth_api
    from core.remote import mcp_gateway_push
    from services.oauth import oauth_account_store
    from services.webhooks import subscription_manager
    naming = oauth_account_store.other_mcps_naming
    data = {"access_token": "xoxp", "extra": {"via_relay": True}}
    order: list[str] = []
    own = tmp_path / "work.json"
    own.write_text(json.dumps(data))
    monkeypatch.setattr(credential_store, "get_account_meta", lambda *a: {})
    monkeypatch.setattr(oauth_account_store, "read_account_token", lambda d, label: dict(data))

    async def revoke(provider_id, token_data, manifest, *, path=None):
        order.append("revoke")
        return True
    monkeypatch.setattr(account_release, "revoke_account", revoke)

    async def cleanup(**kw):
        order.append("subscriptions")
        return 0
    monkeypatch.setattr(subscription_manager, "cleanup_account_subscriptions", cleanup)
    monkeypatch.setattr(credential_store, "list_service_agent_bindings", lambda mcp: [])
    monkeypatch.setattr(oauth_account_store, "delete_account_token",
                        lambda d, label: order.append("file") or own.unlink() or True)
    monkeypatch.setattr(credential_store, "delete_user_credentials", lambda *a: order.append("rows"))

    async def unbind(provider_id, token_data, *, revoked, leaving_user_sub=""):
        order.append(f"unbind:{provider_id}:{revoked}:{own.exists()}")
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    monkeypatch.setattr(mcp_gateway_push, "tick_soon", lambda: None)
    body = SimpleNamespace(mcp_name="slack-mcp", account_label="work")
    user = SimpleNamespace(sub="alice-sub")
    out = asyncio.run(oauth_api._disconnect_locked("slack", "slack", body, user, None, tmp_path))
    assert out == {"status": "ok", "kept_for": []}
    assert order == ["revoke", "subscriptions", "file", "rows", "unbind:slack:True:False"]

    # Another MCP of the provider still names the label: its file is the
    # sibling's too, so only this MCP's subscriptions and rows go.
    order.clear()
    own.write_text(json.dumps(data))
    monkeypatch.setattr(oauth_account_store, "other_mcps_naming", lambda *a: ["slack-two"])
    out = asyncio.run(oauth_api._disconnect_locked("slack", "slack", body, user, None, tmp_path))
    assert out == {"status": "ok", "kept_for": ["slack-two"]}
    assert order == ["subscriptions", "rows"] and own.exists()

    # A tool of the same provider the start could not read names the
    # label: its file is kept for it the same way.
    order.clear()
    monkeypatch.setattr(oauth_account_store, "other_mcps_naming", naming)
    monkeypatch.setattr(mcp_registry, "get_mcps_by_provider", lambda pid: [SimpleNamespace(name="slack-mcp")])
    monkeypatch.setattr(credential_store, "mcps_naming_label", lambda sub, label: ["left-tool", "slack-mcp"])
    _left_out(monkeypatch, "left-tool", provider="slack", label="Left Tool")
    out = asyncio.run(oauth_api._disconnect_locked("slack", "slack", body, user, None, tmp_path))
    assert out == {"status": "ok", "kept_for": ["Left Tool"]}       # by the label its record keeps
    assert order == ["subscriptions", "rows"] and own.exists()
    order.clear()
    _left_out(monkeypatch, "left-tool", provider=None)                # no label read: its name
    out = asyncio.run(oauth_api._disconnect_locked("slack", "slack", body, user, None, tmp_path))
    assert out == {"status": "ok", "kept_for": ["left-tool"]}

    # One of another provider names the same label: the sign-in is this
    # provider's alone, so it is ended as with no other tool.
    order.clear()
    _left_out(monkeypatch, "left-tool", provider="notion")
    out = asyncio.run(oauth_api._disconnect_locked("slack", "slack", body, user, None, tmp_path))
    assert out == {"status": "ok", "kept_for": []}
    assert order == ["revoke", "subscriptions", "file", "rows", "unbind:slack:True:False"]


def test_a_binding_clear_never_unbinds(monkeypatch):
    """A service binding lends the person's own account: clearing it ends
    the agent's use, never the account's route at the relay."""
    from services.agents import offboarding_bindings
    from services.webhooks import subscription_manager

    async def cleanup(**kw):
        return 0

    async def unbind(*a, **kw):
        pytest.fail("a binding clear must not unbind")
    monkeypatch.setattr(subscription_manager, "cleanup_account_subscriptions", cleanup)
    monkeypatch.setattr(credential_store, "remove_service_agent_binding", lambda *a, **kw: True)
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    asyncio.run(offboarding_bindings.clear_binding(
        {"mcp_name": "slack-mcp", "agent_name": "a1", "account_label": "work",
         "account_owner_sub": "alice-sub"}, "alice-sub"))


# ── a tool's removal ───────────────────────────────────────────────────────


def test_a_removed_tool_ends_each_sign_in_but_the_one_another_tool_names(vendor, monkeypatch, tmp_path):
    """Each person's file goes, hosted or not; a personal access token goes
    with no revoke; a label another installed tool names for that person
    stays, file and all; an account with no file counts as nothing."""
    from services.oauth import oauth_account_store
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(credential_store, "list_mcp_accounts", lambda name: [
        {"user_sub": "alice-sub", "account_label": "work", "meta": {}},
        {"user_sub": "alice-sub", "account_label": "shared", "meta": {}},
        {"user_sub": "bob-sub", "account_label": "pat", "meta": {}},
        {"user_sub": "carol-sub", "account_label": "gone", "meta": {}},
    ])
    monkeypatch.setattr(oauth_account_store, "other_mcps_naming",
                        lambda sub, provider, mcp, label: ["slack-two"] if label == "shared" else [])
    monkeypatch.setattr(task_store, "get_username_by_sub",
                        {"alice-sub": "alice", "bob-sub": "bob", "carol-sub": "carol"}.get)
    unbound: list[tuple[str, bool, str]] = []

    async def unbind(provider_id, token_data, *, revoked, leaving_user_sub=""):
        unbound.append((token_data["access_token"], revoked, leaving_user_sub))
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    base = tmp_path / "slack-tokens"
    for user, label, data in (
        ("alice", "work", {"access_token": "xoxp-w", "refresh_token": "r-w", "extra": {"via_relay": True}}),
        ("alice", "shared", {"access_token": "xoxp-s", "extra": {"via_relay": True}}),
        ("bob", "pat", {"access_token": "xoxp-p", "token": "xoxp-p", "extra": {"flow": "personal_access_token"}}),
    ):
        (base / user).mkdir(parents=True, exist_ok=True)
        (base / user / f"{label}.json").write_text(json.dumps(data))

    released = asyncio.run(account_release.release_tool_accounts(_manifest("slack")))
    assert released == account_release.Released(signins=2, unconfirmed=0)
    assert vendor.relayed == [("slack", "r-w")] and vendor.provider.revoked == []
    assert not (base / "alice" / "work.json").exists() and not (base / "bob" / "pat.json").exists()
    assert (base / "alice" / "shared.json").exists()
    assert sorted(unbound) == [("xoxp-p", False, ""), ("xoxp-w", True, "")]


def test_a_vendor_that_does_not_confirm_is_counted(vendor, monkeypatch, tmp_path):
    async def refused(**kw):
        return False
    monkeypatch.setattr(vendor.provider, "revoke", refused)
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(credential_store, "list_mcp_accounts", lambda name: [
        {"user_sub": "alice-sub", "account_label": "work", "meta": {}}])
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "alice")
    d = tmp_path / "slack-tokens" / "alice"
    d.mkdir(parents=True)
    (d / "work.json").write_text(json.dumps({"access_token": "a", "client_id": "c", "extra": {}}))
    released = asyncio.run(account_release.release_tool_accounts(_manifest("slack")))
    assert released == account_release.Released(signins=1, unconfirmed=1)
    assert not (d / "work.json").exists()


def _shared_login(monkeypatch, tmp_path, *people: tuple[str, str]):
    """The removed tool's accounts, each a person's file that carries the
    one login ``U-team``; every other installed tool names only ``kept``."""
    from services.oauth import oauth_account_store
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(credential_store, "list_mcp_accounts", lambda name: [
        {"user_sub": f"{user}-sub", "account_label": label, "meta": {}} for user, label in people
        if label != "kept"])
    monkeypatch.setattr(oauth_account_store, "other_mcps_naming",
                        lambda sub, provider, mcp, label: ["slack-two"] if label == "kept" else [])
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: sub.removesuffix("-sub"))

    async def unbind(*a, **kw):
        return None
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    base = tmp_path / "slack-tokens"
    for user, label in people:
        (base / user).mkdir(parents=True, exist_ok=True)
        (base / user / f"{label}.json").write_text(json.dumps({
            "access_token": f"a-{user}", "refresh_token": f"r-{user}", "client_id": "c",
            "account_id": "U-team", "extra": {}}))
    return base


def test_a_login_two_accounts_of_the_removed_tool_share_is_signed_out_once(vendor, monkeypatch, tmp_path):
    """Two people who signed in with one login (a shared mailbox): the
    service is asked once, both files go, and both count as signed out."""
    base = _shared_login(monkeypatch, tmp_path, ("alice", "team"), ("bob", "team"))
    released = asyncio.run(account_release.release_tool_accounts(_manifest("slack")))
    assert len(vendor.provider.revoked) == 1
    assert released == account_release.Released(signins=2, unconfirmed=0)
    assert not (base / "alice" / "team.json").exists() and not (base / "bob" / "team.json").exists()


def test_a_shared_login_its_service_does_not_confirm_counts_every_account(vendor, monkeypatch, tmp_path):
    asked: list[str] = []

    async def refused(*, token, client_id, client_secret):
        asked.append(token)
        return False
    monkeypatch.setattr(vendor.provider, "revoke", refused)
    _shared_login(monkeypatch, tmp_path, ("alice", "team"), ("bob", "team"), ("carol", "own"))
    released = asyncio.run(account_release.release_tool_accounts(_manifest("slack")))
    assert len(asked) == 1
    assert released == account_release.Released(signins=3, unconfirmed=3)


def test_a_login_an_account_of_a_tool_that_stays_still_uses_is_not_asked_for(vendor, monkeypatch, tmp_path):
    base = _shared_login(monkeypatch, tmp_path, ("alice", "team"), ("bob", "team"), ("carol", "kept"))
    released = asyncio.run(account_release.release_tool_accounts(_manifest("slack")))
    assert vendor.provider.revoked == []
    assert released == account_release.Released(signins=2, unconfirmed=0)
    assert (base / "carol" / "kept.json").exists() and not (base / "bob" / "team.json").exists()


def test_a_github_person_relists_without_the_tool_being_removed(vendor, monkeypatch, tmp_path):
    """The other holders of the removed tool lose their accounts with it:
    only another tool's accounts re-list."""
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    removed, other = _manifest("github"), SimpleNamespace(name="github-two")
    monkeypatch.setattr(mcp_registry, "get_mcps_by_provider", lambda p: [removed, other])
    monkeypatch.setattr(credential_store, "list_mcp_accounts", lambda name: [
        {"user_sub": "alice-sub", "account_label": "gh", "meta": {"kind": "github_app", "user_id": 7}}])
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "alice")
    asked: list[list[str]] = []
    monkeypatch.setattr(credential_store, "accounts_by_github_user",
                        lambda names, uid: asked.append(names) or [])

    async def unbind(*a, **kw):
        return None
    monkeypatch.setattr(relay_events, "unbind_account", unbind)
    d = tmp_path / "github-tokens" / "alice"
    d.mkdir(parents=True)
    (d / "gh.json").write_text(json.dumps({"access_token": "ghu", "refresh_token": "ghr",
                                           "extra": {"via_relay": True, "app_kind": "github_app"}}))
    asyncio.run(account_release.release_tool_accounts(removed))
    assert asked == [["github-two"]]


TOOL = "notes-r30"


@pytest.fixture
def removal(vendor, monkeypatch, tmp_path):
    """An installed tool of the ``slack`` provider with one person's
    signed-in account (its row and its file), removed by the admin's
    route."""
    import uuid

    from api.mcp import mcps as mcps_api
    from core.remote import mcp_gateway_push
    from services.mcp import mcp_manifest_store
    from services.mcp.mcp_registry import CredentialConfig, McpManifest, ServerConfig
    from services.oauth import oauth_account_store
    from services.webhooks import subscription_manager
    from storage.pg import get_conn
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    manifest = McpManifest(
        name=TOOL, label="Notes", description="", version="1.0.0", category="community",
        server=ServerConfig(runtime="python", transport="stdio"), credentials=CredentialConfig(type="none"),
        config=[], env={}, agent_env={}, exclude_from=[], skills=[], assignment_mode="auto",
    )
    manifest.mcp_dir = tmp_path / TOOL
    (manifest.mcp_dir / "server").mkdir(parents=True)
    manifest.credentials = SimpleNamespace(webhooks={}, oauth={"provider_id": "slack"})
    manifests = {TOOL: manifest}
    monkeypatch.setattr(mcp_manifest_store, "_manifests", manifests)
    sub = f"r30-{uuid.uuid4().hex[:8]}"
    task_store.upsert_user(sub, f"{sub}@test.com", "Alice", "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", (sub, sub))
        conn.commit()
    state = SimpleNamespace(manifest=manifest, sub=sub, rescans=0, during_rescan=None,
                            tokens=oauth_account_store.get_token_dir(sub, provider_id="slack"))

    async def rescan():
        state.rescans += 1
        if state.during_rescan is not None:
            await state.during_rescan()
        manifests.pop(TOOL, None)
        return {}

    async def no_subscriptions(name):
        return 0
    monkeypatch.setattr(mcp_registry, "rescan", rescan)
    monkeypatch.setattr(subscription_manager, "cleanup_mcp_subscriptions", no_subscriptions)
    monkeypatch.setattr(mcp_gateway_push, "tick_soon", lambda: None)
    state.remove = lambda: mcps_api._delete_mcp_locked(TOOL)
    state.sign_in = lambda label="work": _sign_in(sub, label)
    (state.tokens / "work.json").write_text(json.dumps({"access_token": "a", "client_id": "c", "extra": {}}))
    credential_store.set_user_credentials(sub, TOOL, {"token": "a"}, "work")
    return state


async def _sign_in(sub: str, label: str) -> str:
    """A sign-in through the one door: the file and the rows it writes."""
    from auth.oauth_providers.base import UserInfo
    from services.oauth import oauth_account_store
    async with oauth_account_store.signin_label(
        user_sub=sub, provider_id="slack", mcp_name=TOOL, hint=label, own_label=label,
        userinfo=UserInfo(email=label, account_id=f"id-{label}"), identity=f"id-{label}", issued="app:c",
    ) as got:
        d = oauth_account_store.get_token_dir(sub, provider_id="slack")
        (d / f"{got}.json").write_text(json.dumps({"access_token": "b", "account_id": f"id-{label}",
                                                   "client_id": "c", "extra": {}}))
        await asyncio.to_thread(credential_store.set_user_credentials, sub, TOOL, {"token": "b"}, got)
        return got


def test_a_removal_ends_the_sign_in_and_says_what_its_service_did_not_confirm(removal, vendor, monkeypatch):
    async def refused(**kw):
        return False
    monkeypatch.setattr(vendor.provider, "revoke", refused)
    out = asyncio.run(removal.remove())
    assert out == {"status": "deleted", "name": TOOL,
                   "notes": ["Its service did not confirm that 1 account was signed out. Each person can "
                             "remove OtoDock's access in their account at the service."]}
    assert not (removal.tokens / "work.json").exists()
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []
    assert not removal.manifest.mcp_dir.exists()


def test_a_folder_a_build_left_without_permissions_goes_whole(removal):
    locked = removal.manifest.mcp_dir / "server" / "build"
    locked.mkdir()
    (locked / "out.bin").write_text("x")
    locked.chmod(0)
    try:
        out = asyncio.run(removal.remove())
    finally:
        if locked.exists():
            locked.chmod(0o700)
    assert out["notes"] == [] and not removal.manifest.mcp_dir.exists()


def test_a_folder_that_stays_is_named(removal, monkeypatch):
    from services.mcp import mcp_installer

    def stuck(path):
        raise PermissionError("busy")
    monkeypatch.setattr(mcp_installer, "remove_tree", stuck)
    out = asyncio.run(removal.remove())
    assert out["notes"] == [f"Some of its files are still in {removal.manifest.mcp_dir}."]


def test_an_installations_token_files_are_reaped_once_its_rows_are_gone(removal, monkeypatch):
    from services.oauth import github_apps
    order: list[str] = []
    rows = credential_store.delete_all_mcp_credentials
    monkeypatch.setattr(credential_store, "list_service_agent_bindings", lambda name: [
        {"installation_id": "42"}, {"installation_id": ""}, {"installation_id": "42"}])
    monkeypatch.setattr(credential_store, "delete_all_mcp_credentials",
                        lambda name: order.append("rows") or rows(name))
    monkeypatch.setattr(github_apps, "reap_if_orphan",
                        lambda provider_id, iid: order.append(f"reap:{provider_id}:{iid}") or True)
    asyncio.run(removal.remove())
    assert order == ["rows", "reap:slack:42"]


def test_a_removal_cut_after_the_release_completes_when_done_again(removal, monkeypatch):
    """The files went, the rows stayed: the account reads as needing a new
    sign-in, and the removal done again completes."""
    from storage.mcp import mcp_store
    data = mcp_store.delete_mcp_all_data
    cuts = [RuntimeError("cut")]

    def cut_once(*a):
        if cuts:
            raise cuts.pop()
        return data(*a)
    monkeypatch.setattr(mcp_store, "delete_mcp_all_data", cut_once)
    with pytest.raises(RuntimeError):
        asyncio.run(removal.remove())
    assert not (removal.tokens / "work.json").exists()
    assert [a["account_label"] for a in credential_store.list_user_accounts(removal.sub, TOOL)] == ["work"]
    assert not account_release.being_removed(TOOL) and mcp_registry.get_manifest(TOOL) is not None
    assert asyncio.run(removal.remove())["status"] == "deleted"
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []
    assert mcp_registry.get_manifest(TOOL) is None


def test_a_sign_in_during_a_removal_is_not_kept(removal):
    from services.oauth import mcp_authorization, oauth_account_store

    async def go():
        with account_release.removing(TOOL):
            await removal.sign_in("late")
    with pytest.raises(mcp_authorization.AuthorizationError, match=oauth_account_store.SIGNIN_NOT_KEPT):
        asyncio.run(go())
    assert not (removal.tokens / "late.json").exists()
    assert [a["account_label"] for a in credential_store.list_user_accounts(removal.sub, TOOL)] == ["work"]


def test_a_sign_in_for_a_tool_no_longer_installed_says_so(removal):
    from services.mcp import mcp_manifest_store
    from services.oauth import mcp_authorization, oauth_account_store
    mcp_manifest_store._manifests.pop(TOOL)
    with pytest.raises(mcp_authorization.AuthorizationError) as refused:
        asyncio.run(removal.sign_in("late"))
    assert str(refused.value) == oauth_account_store.SIGNIN_TOOL_GONE
    assert not (removal.tokens / "late.json").exists()


def test_a_sign_in_not_kept_leaves_the_file_another_tool_names(removal, monkeypatch):
    """The label is another installed tool's too: its file stays, and only
    this tool's row goes."""
    from services.oauth import mcp_authorization, oauth_account_store
    (removal.tokens / "shared.json").write_text(json.dumps({"access_token": "s", "extra": {}}))
    credential_store.set_user_credentials(removal.sub, TOOL, {"token": "s"}, "shared")
    monkeypatch.setattr(oauth_account_store, "other_mcps_naming",
                        lambda sub, provider, mcp, label: ["slack-two"] if label == "shared" else [])
    with account_release.removing(TOOL), pytest.raises(mcp_authorization.AuthorizationError):
        oauth_account_store.undo_if_removed(removal.sub, "slack", TOOL, "shared")
    assert (removal.tokens / "shared.json").exists()
    assert [a["account_label"] for a in credential_store.list_user_accounts(removal.sub, TOOL)] == ["work"]


def _left_out(monkeypatch, name: str, *, provider: str | None, label: str = "") -> None:
    """``name`` is a tool the start could not read (``tool_envs``), whose
    manifest names ``provider`` (``None``: known by its folder alone)."""
    from services.mcp import tool_envs
    monkeypatch.setattr(tool_envs, "_unreadable",
                        (tool_envs.Unreadable(name=name, folder=name, label=label, provider=provider),))


@pytest.mark.parametrize("provider", ["slack", None], ids=["the same provider", "known by its folder alone"])
def test_a_removal_keeps_a_sign_in_a_tool_the_start_could_not_read_names(removal, vendor, monkeypatch, provider):
    """The label is a left-out tool's too, of the same provider or of one
    that cannot be read: nothing is signed out at the service and its file
    stays; only the removed tool's rows go."""
    credential_store.set_user_credentials(removal.sub, "left-r30", {"token": "a"}, "work")
    _left_out(monkeypatch, "left-r30", provider=provider)
    assert asyncio.run(removal.remove())["status"] == "deleted"
    assert vendor.provider.revoked == [] and vendor.relayed == []
    assert (removal.tokens / "work.json").exists()
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []
    assert [a["account_label"] for a in credential_store.list_user_accounts(removal.sub, "left-r30")] == ["work"]


def test_a_removal_ends_a_sign_in_a_left_out_tool_of_another_provider_names(removal, vendor, monkeypatch):
    """A label is the login's own name, the same text at several vendors:
    a left-out tool of another provider shares no file, so the account is
    signed out and its file goes, as with no other tool."""
    credential_store.set_user_credentials(removal.sub, "left-r30", {"token": "a"}, "work")
    _left_out(monkeypatch, "left-r30", provider="notion")
    assert asyncio.run(removal.remove())["status"] == "deleted"
    assert vendor.provider.revoked == ["a"]
    assert not (removal.tokens / "work.json").exists()
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []


def test_a_sign_in_not_kept_leaves_the_file_a_tool_the_start_could_not_read_names(removal, monkeypatch):
    from services.oauth import mcp_authorization, oauth_account_store
    (removal.tokens / "shared.json").write_text(json.dumps({"access_token": "s", "extra": {}}))
    credential_store.set_user_credentials(removal.sub, TOOL, {"token": "s"}, "shared")
    credential_store.set_user_credentials(removal.sub, "left-r30", {"token": "s"}, "shared")
    _left_out(monkeypatch, "left-r30", provider="slack")
    with account_release.removing(TOOL), pytest.raises(mcp_authorization.AuthorizationError):
        oauth_account_store.undo_if_removed(removal.sub, "slack", TOOL, "shared")
    assert (removal.tokens / "shared.json").exists()
    assert [a["account_label"] for a in credential_store.list_user_accounts(removal.sub, TOOL)] == ["work"]


def test_a_sign_in_once_the_rows_are_gone_and_before_the_rescan_ends_is_not_kept(removal):
    """The rows, the hosts, the container and the folder went; the registry
    still lists the tool until the rescan ends: the mark covers it."""
    from services.oauth import mcp_authorization
    refused: list[str] = []

    async def late():
        try:
            await removal.sign_in("late")
        except mcp_authorization.AuthorizationError as e:
            refused.append(str(e))
    removal.during_rescan = late
    asyncio.run(removal.remove())
    assert refused == ["The tool is being removed. The sign-in was not kept."]
    assert not (removal.tokens / "late.json").exists()
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []


def test_a_sign_in_after_the_removal_is_not_kept(removal):
    from services.oauth import mcp_authorization
    asyncio.run(removal.remove())
    with pytest.raises(mcp_authorization.AuthorizationError):
        asyncio.run(removal.sign_in("later"))
    assert not (removal.tokens / "later.json").exists()
    assert credential_store.list_user_accounts(removal.sub, TOOL) == []


def test_a_sign_in_never_waits_for_the_tools_install_lock(removal):
    """An install, an update or a source change holds the tool's lock for
    minutes: a sign-in meanwhile answers at once, and is kept."""
    from core.credentials import catalog_install_registry

    async def go():
        async with catalog_install_registry.lock_for(TOOL):
            return await asyncio.wait_for(removal.sign_in("fresh"), timeout=5)
    assert asyncio.run(go()) == "fresh"
    assert (removal.tokens / "fresh.json").exists()
