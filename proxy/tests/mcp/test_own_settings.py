"""Where a setting each person may set can stand
(``mcp_manifest_types.own_settings``), as the parse, the install rule and
the catalog's gate all read it: on a tool that starts its own program for
each session and keeps a plain account for each person, never on a password,
a network target's address, an admin's per-agent field or a setting a
package reads by name. The 2.0 form (an optional credentials field named
like a config row) is the mark where the mark may stand and stays a
credentials field elsewhere.

Run: cd proxy && venv/bin/python -m pytest tests/mcp/test_own_settings.py -q
"""

from __future__ import annotations

import copy
import json

import pytest

from services.mcp import (
    mcp_manifest_parse,
    mcp_manifest_store,
    mcp_manifest_types as mt,
)


def _tool(**over) -> dict:
    data = {
        "name": "own-tool", "label": "Own Tool", "version": "1.0.0", "description": "d", "category": "community",
        "server": {"runtime": "python", "transport": "stdio", "command": "venv/bin/python", "args": ["s.py"],
                   "source": "pypi:own-tool==1.0.0"},
        "credentials": {"type": "per_user", "label": "Own Tool",
                        "fields": [{"key": "OWN_PASSWORD", "label": "Password", "input_type": "password"}]},
        "config": [{"key": "OWN_SERVER", "label": "Server", "input_type": "text", "default": "https://tool.example",
                    "user_overridable": True}],
    }
    for key, value in over.items():
        data[key] = value
    return data


def test_a_tool_started_for_each_session_with_a_plain_account_takes_the_mark():
    got = mt.own_settings(_tool())
    assert got.keys == {"OWN_SERVER"} and got.refusals == () and got.from_credentials == frozenset()


@pytest.mark.parametrize("change, sentence", [
    ({"server": {"runtime": "docker", "docker_compose": "docker-compose.yml"}},
     "Own Tool runs one copy for every chat, so its package cannot let each person set Server."),
    ({"server": {"runtime": "python", "transport": "streamable-http", "command": "x"}},
     "Own Tool runs one copy for every chat, so its package cannot let each person set Server."),
    ({"server": {"runtime": "python", "transport": ["stdio"], "command": "x"}},
     "Own Tool runs one copy for every chat, so its package cannot let each person set Server."),
    ({"server": {"source": "remote:mcp.vendor.example", "transport": "streamable-http",
                 "url_template": "https://mcp.vendor.example/mcp"}},
     "Own Tool runs on its vendor's server, so its package cannot let each person set Server."),
    ({"server": {"runtime": "none"}},
     "Own Tool starts no program of its own, so its package cannot let each person set Server."),
    ({"server": {}}, "Own Tool starts no program of its own, so its package cannot let each person set Server."),
    ({"credentials": {"type": "per_user", "oauth": {"provider_id": "x"}}},
     "Own Tool signs each person in with its vendor, so its package cannot let each person set Server."),
    ({"credentials": {"type": "none"}},
     "Own Tool keeps no account for each person, so its package cannot let each person set Server."),
    ({"credentials": {"type": "infra", "fields": []}},
     "Own Tool keeps no account for each person, so its package cannot let each person set Server."),
])
def test_every_other_kind_refuses_the_mark_with_its_sentence(change, sentence):
    got = mt.own_settings(_tool(**change))
    assert got.keys == frozenset() and got.refusals == (sentence,)


def test_the_kinds_follow_the_runtimes():
    """A runtime added to the manifest types is judged here with no second
    list: only one that installs on the host and runs a process takes it."""
    for name, rt in mt.RUNTIMES_BY_NAME.items():
        got = mt.own_settings(_tool(server={**_tool()["server"], "runtime": name}))
        assert bool(got.keys) is (rt.installed and rt.process and not rt.container), name


def _with_row(**row) -> dict:
    data = _tool()
    data["config"] = [{**data["config"][0], **row}]
    return data


@pytest.mark.parametrize("change, sentence", [
    (lambda d: d["config"][0].update(input_type="password"),
     "Server of Own Tool is a password, so its package cannot let each person set it."),
    (lambda d: d.update(network_targets=[{"host_key": "OWN_SERVER", "source": "per_user_credential"}]),
     "OtoDock opens the network for Own Tool at Server, so its package cannot let each person set it."),
    (lambda d: d.update(network_targets=[{"host_key": "OTHER", "port_key": "OWN_SERVER", "source": "config"}]),
     "OtoDock opens the network for Own Tool at Server, so its package cannot let each person set it."),
    (lambda d: d.update(instances={"fields": [{"key": "OWN_SERVER"}]}),
     "An admin sets Server of Own Tool for each agent, so its package cannot let each person set it."),
    (lambda d: d.update(env={"URL": "${config:own-tool:OWN_SERVER}/api"}),
     "Own Tool reads Server itself, with the admin's value, so its package cannot let each person set it."),
    (lambda d: (d["config"][0].update(key="ÜBER_SERVER"), d.update(env={"URL": "${config:own-tool:ÜBER_SERVER}"})),
     "Own Tool reads Server itself, with the admin's value, so its package cannot let each person set it."),
])
def test_a_setting_otodock_uses_or_a_secret_refuses_the_mark(change, sentence):
    data = _tool()
    change(data)
    got = mt.own_settings(data)
    assert got.keys == frozenset() and got.refusals == (sentence,)


def test_a_token_in_another_package_refuses_the_mark_at_either_install():
    reader = {"name": "reader", "label": "Reader", "env": {"URL": "${config:own-tool:OWN_SERVER}"}}
    got = mt.own_settings(_tool(), [reader])
    assert got.keys == frozenset()
    assert got.refusals == ("Reader reads Server of Own Tool, so its package cannot let each person set it.",)
    # The reader installed after the tool: it is the one refused.
    assert mt.own_settings(reader, [_tool()]).refusals == (
        "Reader reads Server of Own Tool, which each person sets for themselves. A package can read only "
        "a setting an admin sets.",)
    # A token naming an admin's setting of a tool reads nothing a person sets.
    plain = _tool()
    plain["config"][0]["user_overridable"] = False
    assert mt.own_settings(reader, [plain]).refusals == ()


def test_the_2_0_form_is_the_mark_where_it_may_stand():
    """OBS Studio's 2.0 package: an optional credentials field named like a
    config row. On a tool started for each session it is the row's mark and
    leaves the credentials fields, so a 2.0 install's saved rows count with
    no step; on a container tool it stays a credentials field, as 2.0 read
    it, and nothing is refused."""
    data = _tool()
    data["config"][0].pop("user_overridable")
    data["credentials"]["fields"].append({"key": "OWN_SERVER", "label": "Server", "required": False})
    got = mt.own_settings(data)
    assert got.keys == {"OWN_SERVER"} and got.from_credentials == {"OWN_SERVER"} and got.refusals == ()
    in_container = copy.deepcopy(data)
    in_container["server"] = {"runtime": "docker", "docker_compose": "docker-compose.yml"}
    assert mt.own_settings(in_container) == mt.OwnSettings()
    required = copy.deepcopy(data)
    required["credentials"]["fields"][-1]["required"] = True
    assert mt.own_settings(required) == mt.OwnSettings()


# A secret is never a person's setting, whatever the package's shape: a key
# is judged by every row and every account field it has.

def _password_field(**over) -> dict:
    return {"key": "OWN_SERVER", "label": "Server", "input_type": "password", **over}


@pytest.mark.parametrize("change, sentence", [
    # A marked row named like the account's password field.
    (lambda d: d["credentials"]["fields"].append(_password_field()),
     "Server of Own Tool is a password, so its package cannot let each person set it."),
    # ... and like a required password field.
    (lambda d: d["credentials"]["fields"].append(_password_field(required=True)),
     "Server of Own Tool is a password, so its package cannot let each person set it."),
    # One key in two rows, one of them a password.
    (lambda d: d["config"].append({"key": "OWN_SERVER", "label": "Server key", "input_type": "password"}),
     "Server of Own Tool is a password, so its package cannot let each person set it."),
    # A marked row named like a required field of the account that is no password.
    (lambda d: d["credentials"]["fields"].append({"key": "OWN_SERVER", "label": "Server", "required": True}),
     "Server of Own Tool is a field of each person's account, so its package cannot let each person set it."),
    (lambda d: d["credentials"]["fields"].append({"key": "OWN_SERVER", "label": "Server"}),
     "Server of Own Tool is a field of each person's account, so its package cannot let each person set it."),
])
def test_a_key_is_judged_by_all_its_rows_and_the_accounts_fields(change, sentence):
    data = _tool()
    change(data)
    got = mt.own_settings(data)
    assert got.keys == frozenset() and got.refusals == (sentence,)


@pytest.mark.parametrize("change", [
    # The 2.0 form whose field is a password stays a credentials field.
    lambda d: d["credentials"]["fields"][-1].update(input_type="password"),
    # The 2.0 form on a key OtoDock uses or an admin sets per agent stays one too.
    lambda d: d.update(network_targets=[{"host_key": "OWN_SERVER", "source": "per_user_credential"}]),
    lambda d: d.update(instances={"fields": [{"key": "OWN_SERVER"}]}),
    lambda d: d.update(env={"URL": "${config:own-tool:OWN_SERVER}"}),
])
def test_the_2_0_form_stays_a_credentials_field_where_the_mark_may_not_stand(tmp_path, change):
    data = _tool()
    data["config"][0].pop("user_overridable")
    data["credentials"]["fields"].append({"key": "OWN_SERVER", "label": "Server", "required": False})
    change(data)
    assert mt.own_settings(data) == mt.OwnSettings()
    m = _parsed(tmp_path, data)
    assert "OWN_SERVER" in [f["key"] for f in m.credentials.fields]
    assert [f.key for f in m.config if f.user_overridable] == []


_ODD_KEYS = [
    ("a network target", lambda d: d.update(network_targets=[{"host_key": ["H"], "port_key": {"p": 1}}])),
    ("an instance field", lambda d: d.update(instances={"fields": [{"key": ["K"]}]})),
    ("an account field", lambda d: d["credentials"]["fields"].append({"key": ["K"], "required": False})),
    ("a config row", lambda d: d["config"].append({"key": ["K"], "label": "Odd"})),
]


@pytest.mark.parametrize("where, change", _ODD_KEYS)
def test_a_key_that_is_no_text_names_nothing_and_raises_nothing(tmp_path, where, change):
    """2.0 read such a package. The rule and the parse read it on 2.1 too,
    and the mark on the package's real setting is judged as before."""
    data = _tool()
    change(data)
    assert mt.own_settings(data).keys == {"OWN_SERVER"}, where
    assert mt.own_settings(_tool(), [data]).refusals == ()
    m = _parsed(tmp_path, data)
    assert [f.key for f in m.config if f.user_overridable] == ["OWN_SERVER"]


def test_the_registry_starts_with_a_package_whose_key_is_no_text(temp_db, tmp_path, monkeypatch):
    import config
    odd = _tool(name="odd-tool", label="Odd Tool")
    for _where, change in _ODD_KEYS:
        change(odd)
    for data in (odd, _tool()):
        folder = tmp_path / "custom" / data["name"]
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(data))
    monkeypatch.setattr(config, "MCPS_DIR", tmp_path)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})
    found = mcp_manifest_store.scan_manifests()
    assert {"odd-tool", "own-tool"} <= set(found)
    assert [f.key for f in found["odd-tool"].config if f.user_overridable] == ["OWN_SERVER"]
    # An upload of it, and an agent's check of it, answer with sentences.
    from services.community import mcp_install_rules, package_check
    for check in (mcp_install_rules._validate_manifest, package_check._validate_manifest):
        assert isinstance(check(odd), list)


def _nested(bottom: str, depth: int = 5000) -> dict:
    """The plain package with one block nested ``depth`` deep, ``bottom`` at
    its end, as the text a reader gets (the JSON writer stops far earlier)."""
    text = json.dumps(_tool(name="deep-tool", label="Deep Tool"))
    block = '{"a": ' * depth + json.dumps(bottom) + "}" * depth
    return json.loads(text[:-1] + ', "x_deep": ' + block + "}")


def test_a_package_nested_very_deep_is_read_to_its_end(temp_db, tmp_path, monkeypatch):
    """The rule reads a package's texts however deep it nests, so neither
    the rule, the parse, the registry's scan, the install rule nor the
    package check stops on one."""
    import config
    deep = _nested("plain")
    assert mt.own_settings(deep).keys == {"OWN_SERVER"}
    assert mt.own_settings(_nested("${config:deep-tool:OWN_SERVER}")).refusals == (
        "Deep Tool reads Server itself, with the admin's value, so its package cannot let each person set it.",)
    for data in (deep, _tool()):
        folder = tmp_path / "custom" / data["name"]
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(
            json.dumps({k: v for k, v in data.items() if k != "x_deep"})[:-1]
            + (', "x_deep": ' + '{"a": ' * 5000 + '"plain"' + "}" * 5000 + "}" if "x_deep" in data else "}"))
    monkeypatch.setattr(config, "MCPS_DIR", tmp_path)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})
    found = mcp_manifest_store.scan_manifests()
    assert {"deep-tool", "own-tool"} <= set(found)
    assert [f.key for f in found["deep-tool"].config if f.user_overridable] == ["OWN_SERVER"]
    from services.community import mcp_install_rules, package_check
    for check in (mcp_install_rules._validate_manifest, package_check._validate_manifest):
        assert isinstance(check(deep), list)


def _parsed(tmp_path, data: dict):
    folder = tmp_path / data["name"]
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps(data))
    return mcp_manifest_parse._parse_manifest(folder / "manifest.json")


def test_the_parse_keeps_a_rows_description_for_its_info_button(tmp_path):
    data = _tool()
    data["config"][0]["description"] = "Where mail goes."
    data["config"].append({"key": "OWN_PORT", "label": "Port", "description": ["not", "text"]})
    m = _parsed(tmp_path, data)
    assert {f.key: f.description for f in m.config} == {"OWN_SERVER": "Where mail goes.", "OWN_PORT": ""}


def test_the_parse_asks_the_one_function(tmp_path):
    data = _tool()
    data["config"][0].pop("user_overridable")
    data["credentials"]["fields"].append({"key": "OWN_SERVER", "label": "Server", "required": False})
    m = _parsed(tmp_path, data)
    assert [f.key for f in m.config if f.user_overridable] == ["OWN_SERVER"]
    assert [f["key"] for f in m.credentials.fields] == ["OWN_PASSWORD"]
    refused = _with_row(input_type="password")
    refused["name"] = "refused-tool"
    m = _parsed(tmp_path, refused)
    assert [f.key for f in m.config if f.user_overridable] == []


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """The packages the install rule reads beside the incoming one."""
    held: dict = {}

    def add(data: dict):
        held[data["name"]] = _parsed(tmp_path, data)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", held)
    return add


def test_the_install_rule_and_the_package_check_say_each_sentence(installed):
    from services.community import mcp_install_rules, package_check
    container = _tool(server={"runtime": "docker", "docker_compose": "docker-compose.yml"})
    sentence = "Own Tool runs one copy for every chat, so its package cannot let each person set Server."
    assert sentence in mcp_install_rules._validate_manifest(container)
    assert sentence in package_check._validate_manifest(container)
    assert not [e for e in mcp_install_rules._validate_manifest(_tool()) if "each person" in e]
    installed({"name": "reader", "label": "Reader", "version": "1.0.0", "description": "d",
               "category": "community", "server": {"runtime": "none"},
               "env": {"URL": "${config:own-tool:OWN_SERVER}"}})
    assert ("Reader reads Server of Own Tool, so its package cannot let each person set it."
            in mcp_install_rules._validate_manifest(_tool()))


def test_no_shipped_manifest_carries_a_mark_the_rule_refuses():
    from tests._paths import REPO_ROOT
    for path in sorted((REPO_ROOT / "mcps" / "custom").glob("*/manifest.json")):
        data = json.loads(path.read_text())
        assert mt.own_settings(data).refusals == (), path.parent.name
