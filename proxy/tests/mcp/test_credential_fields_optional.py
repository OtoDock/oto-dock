"""``credentials.fields`` honours ``"required": false``: an optional field
left unset keeps the MCP in the session, a required one an account lacks
leaves it out with a reason naming the field, and the save route accepts an
account without its optional fields (or an edit adding only one). A setting
each person may set: a session takes the value of the account it uses and of
no other, an empty value means the admin's, and nothing else of the record
reaches the tool."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from services.oauth import credential_resolver
from storage.identity import credential_store

SCHEMA = {
    "type": "per_user", "label": "Email",
    "fields": [
        {"key": "EMAIL_USER", "label": "User"},
        {"key": "EMAIL_PASSWORD", "label": "Password", "required": True},
        {"key": "EMAIL_ADDRESS", "label": "Sender address", "required": False},
        {"key": "SIGNATURE", "label": "Signature", "required": "false"},  # a string: required
    ],
}


def test_which_fields_are_required():
    assert credential_resolver.required_field_keys(SCHEMA) == [
        "EMAIL_USER", "EMAIL_PASSWORD", "SIGNATURE"]
    assert credential_resolver.missing_required_labels(
        SCHEMA, {"EMAIL_USER": "u", "EMAIL_PASSWORD": "p"}) == ["Signature"]


@pytest.fixture
def account(monkeypatch):
    held: dict[str, str] = {}
    monkeypatch.setattr(credential_resolver, "pick_account",
                        lambda mcp, agent, user_sub=None: credential_resolver.AccountRef(
                            label="default", owner_sub="u1"))
    monkeypatch.setattr(credential_store, "get_user_credentials", lambda sub, mcp, label: dict(held))
    from storage.mcp import mcp_store
    monkeypatch.setattr(mcp_store, "get_mcp_config_values", lambda n: {})
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: None)
    return held


def test_an_optional_field_left_unset_keeps_the_mcp(account):
    account.update({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": ""})
    env = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert env == {"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": ""}


def test_a_required_field_the_account_lacks_is_named(account, monkeypatch):
    """A field that became required on an upgrade: the people whose account
    lacks it lose the MCP, and the session says which field."""
    from services.mcp import mcp_registry
    account.update({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p"})
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements",
                        lambda agent: [type("M", (), {"name": "email"})()])
    monkeypatch.setattr(mcp_registry, "get_credential_schema", lambda name: SCHEMA)
    result = credential_resolver.resolve_credentials("agent", "u1", task_scope="user")
    assert "email" in result.excluded_mcps
    assert result.exclusion_reasons["email"].startswith("Email needs Signature")


def test_a_field_turned_optional_removes_nobody(account, monkeypatch):
    from services.mcp import mcp_registry
    account.update({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"})
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements",
                        lambda agent: [type("M", (), {"name": "email"})()])
    monkeypatch.setattr(mcp_registry, "get_credential_schema", lambda name: SCHEMA)
    result = credential_resolver.resolve_credentials("agent", "u1", task_scope="user")
    assert "email" in result.available_mcps


def test_an_infra_mcp_whose_fields_are_all_optional_needs_no_save(monkeypatch):
    monkeypatch.setattr(credential_store, "get_infra_credentials", lambda n: {})
    optional = {"fields": [{"key": "A", "required": False}]}
    assert credential_resolver._resolve_infra("x", optional) == {}
    assert credential_resolver._resolve_infra("x", {"fields": [{"key": "A"}]}) is None
    assert credential_resolver._resolve_infra("x", {"fields": []}) == {}


# ---------------------------------------------------------------------------
# A person's own value for a setting
# ---------------------------------------------------------------------------

def _marked_manifest():
    from types import SimpleNamespace

    from services.mcp.mcp_manifest_types import ConfigField
    return SimpleNamespace(name="email", credentials=SimpleNamespace(fields=SCHEMA["fields"]), config=[
        ConfigField(key="SMTP_HOST", label="Mail server", default="smtp.tool.example", user_overridable=True),
        ConfigField(key="SEND_LIMIT", label="Send limit", default="5"),
    ])


_MARKED = _marked_manifest()


@pytest.fixture
def records(monkeypatch):
    """Each account's record by (owner, label); the account a session uses
    is the person's ``default`` in their scope, the lender's ``lent`` in
    the agent's."""
    held: dict[tuple[str, str], dict[str, str]] = {}

    def pick(mcp, agent, user_sub=None, only_owner=None, **_kw):
        if user_sub:
            return credential_resolver.AccountRef(label="default", owner_sub=user_sub)
        return credential_resolver.AccountRef(label="lent", owner_sub="lender")
    monkeypatch.setattr(credential_resolver, "pick_account", pick)
    monkeypatch.setattr(credential_store, "get_user_credentials",
                        lambda sub, mcp, label: dict(held.get((sub, label), {})))
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store
    monkeypatch.setattr(mcp_store, "get_mcp_config_values", lambda n: {"SMTP_HOST": "smtp.admin.example",
                                                                        "SEND_LIMIT": "50"})
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: _MARKED)
    return held


_PASS = {"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"}


def test_an_accounts_own_value_counts_and_nothing_else_of_its_record(records):
    records[("u1", "default")] = {**_PASS, "SMTP_HOST": "smtp.mine.example", "SEND_LIMIT": "9999",
                                  "JUNK": "x"}
    env = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert env == {**_PASS, "SMTP_HOST": "smtp.mine.example", "SEND_LIMIT": "50"}


def test_an_empty_own_value_means_the_admins(records):
    records[("u1", "default")] = {**_PASS, "SMTP_HOST": ""}
    env = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert env is not None and env["SMTP_HOST"] == "smtp.admin.example"


def test_a_session_takes_the_values_of_the_account_it_uses_and_no_other(records):
    """A person's chat reads their own account; a session that runs as the
    agent reads the account lent to the agent, never the value of the person
    in the chat, whose own account holds one."""
    records[("u1", "default")] = {**_PASS, "SMTP_HOST": "smtp.u1.example"}
    records[("u1", "work")] = {**_PASS, "SMTP_HOST": "smtp.u1-work.example"}
    records[("lender", "lent")] = {**_PASS, "SMTP_HOST": "smtp.lender.example"}
    mine = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert mine is not None and mine["SMTP_HOST"] == "smtp.u1.example"
    agents = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "agent", agent_name="a")
    assert agents is not None and agents["SMTP_HOST"] == "smtp.lender.example"
    records[("lender", "lent")] = dict(_PASS)
    agents = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "agent", agent_name="a")
    assert agents is not None and agents["SMTP_HOST"] == "smtp.admin.example"


def test_a_chat_on_a_persons_other_account_takes_that_accounts_values(records, monkeypatch):
    """A chat that chose the person's second account (a switch, or the
    agent's own choice) takes that account's password with that account's
    value, never the default account's."""
    monkeypatch.setattr(credential_resolver, "pick_account", lambda mcp, agent, user_sub=None, **_kw:
                        credential_resolver.AccountRef(label="work", owner_sub=user_sub))
    records[("u1", "default")] = {**_PASS, "EMAIL_PASSWORD": "p-home", "SMTP_HOST": "smtp.home.example"}
    records[("u1", "work")] = {**_PASS, "EMAIL_PASSWORD": "p-work", "SMTP_HOST": "smtp.work.example"}
    env = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert env is not None
    assert (env["EMAIL_PASSWORD"], env["SMTP_HOST"]) == ("p-work", "smtp.work.example")
    records[("u1", "work")] = {**_PASS, "EMAIL_PASSWORD": "p-work"}
    env = credential_resolver._resolve_per_user("email", SCHEMA, "u1", "user", agent_name="a")
    assert env is not None
    assert (env["EMAIL_PASSWORD"], env["SMTP_HOST"]) == ("p-work", "smtp.admin.example")


# ---------------------------------------------------------------------------
# The save route
# ---------------------------------------------------------------------------

@pytest.fixture
def save(monkeypatch):
    from api.mcp import credentials as api
    from auth.providers import UserContext
    stored: dict[str, str] = {}
    written = []
    cleared: list[str] = []
    monkeypatch.setattr(api, "_get_cred_schema", lambda n: SCHEMA)
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda n: _MARKED)
    monkeypatch.setattr(credential_store, "get_user_credentials", lambda sub, mcp, label: dict(stored))
    monkeypatch.setattr(credential_store, "set_user_credentials",
                        lambda sub, mcp, creds, label, clear=(): written.append(creds) or cleared.extend(clear))
    monkeypatch.setattr(credential_store, "set_account_display_email", lambda *a: None)
    user = UserContext(sub="u1", email="u@x", name="u", role="member")

    async def _put(creds: dict, label: str | None = None):
        body = api.SetCredentialRequest(credentials=creds, **({"account_label": label} if label else {}))
        return await api.set_my_integration("email", body, user)
    _put.cleared = cleared  # type: ignore[attr-defined]
    return _put, stored, written


@pytest.mark.asyncio
async def test_a_new_accounts_label_is_one_plain_line(save):
    """The label is the person's own word for the account, and their agents
    read it in their prompt. An account saved before the rule keeps its
    label: an edit of it is not refused."""
    put, stored, written = save
    full = {"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"}
    for label in ("two\nlines", "back`tick", "x" * 65):
        with pytest.raises(HTTPException) as ei:
            await put(full, label)
        assert ei.value.status_code == 400 and "label" in ei.value.detail
    assert written == []
    await put(full, "work mail")
    stored.update(full)
    await put({"EMAIL_ADDRESS": "me@example.com"}, "x" * 65)
    assert len(written) == 2


@pytest.mark.asyncio
async def test_an_account_without_its_optional_fields_saves(save):
    put, stored, written = save
    await put({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s", "JUNK": "x"})
    assert written == [{"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"}]


@pytest.mark.asyncio
async def test_an_edit_adding_an_optional_field_alone_saves(save):
    put, stored, written = save
    stored.update({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"})
    await put({"EMAIL_ADDRESS": "me@example.com"})
    assert written == [{"EMAIL_ADDRESS": "me@example.com"}]


@pytest.mark.asyncio
async def test_a_required_field_nobody_gave_is_refused(save):
    put, stored, written = save
    with pytest.raises(HTTPException) as ei:
        await put({"EMAIL_USER": "u", "EMAIL_ADDRESS": "x"})
    assert ei.value.status_code == 400
    assert "EMAIL_PASSWORD" in ei.value.detail and "EMAIL_ADDRESS" not in ei.value.detail
    assert written == []


@pytest.mark.asyncio
async def test_an_own_value_is_saved_and_an_emptied_one_is_cleared(save):
    """A setting each person may set is kept with the account; emptied, its
    row goes, so the admin's value counts again. A credentials field saved
    empty is kept as today, and a setting nobody may set is never stored."""
    put, stored, written = save
    stored.update({"EMAIL_USER": "u", "EMAIL_PASSWORD": "p", "SIGNATURE": "s"})
    await put({"SMTP_HOST": "smtp.mine.example", "SEND_LIMIT": "9999"})
    assert written[-1] == {"SMTP_HOST": "smtp.mine.example"} and put.cleared == []
    await put({"SMTP_HOST": "", "SIGNATURE": ""})
    assert written[-1] == {"SIGNATURE": ""} and put.cleared == ["SMTP_HOST"]

