"""Credential-broker activation (Sub-step A: assembly + remote inject).

Two halves:

1. ``build_session_mcp_config`` now returns a 4th element — a per-MCP
   ``SecretBundle`` map keyed by the mcpServers key (server_name or mcp name),
   carrying that one MCP's resolver creds + instance field_values + HTTP bearer.
   Heavy collaborators (DB / credential resolver / server-config builder) are
   stubbed so this isolates the assembly logic.

2. The remote rewriters inject the per-(session, mcp) cap-token into each stdio
   server that has a bundle — and ONLY those — so the satellite wraps + fetches.
   The satellite-path resolvers are stubbed so this isolates token injection.

The secret-strip at source now removes the PURE secrets from the flat union + the
config files (each MCP gets them via its bundle); these tests assert both the broker plumbing and the
strip (flat env stripped, bundle filtered to secrets, OTO_STRIP_KEYS injected).
"""

import copy
import json
import sys
from types import SimpleNamespace

import pytest

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

from core import placement
from core.credentials import mcp_broker
from tests._git_env import git_keys, with_session_git

# ---------------------------------------------------------------------------
# Half 1 — bundle assembly in build_session_mcp_config
# ---------------------------------------------------------------------------


class _FakeManifest:
    def __init__(self, name, *, server_name=None, instances=None, hosted=None,
                 proxy_callbacks=False, runtime="python", oauth=None):
        self.name = name
        self.label = name
        # A bundled tool: it comes with a compute machine's image, so no
        # machine has to have built it before a session there gets it.
        self.category = "custom"
        self.server_name = server_name
        self.exclude_from = []
        self.instances = instances
        self.hosted = hosted
        self.audience = ""
        # Mirror the McpManifest fields the local build path reads, with the
        # real dataclass defaults. server.proxy_callbacks gates the bearer-swap
        # lifting (true for proxy-terminable localhost MCPs like github/m365);
        # agent_env/env carry secret/non-secret injection; the rest are the
        # eligibility / device / network axes build_session_mcp_config consults.
        # transport "stdio" (NOT "none" — that now means a context-only MCP,
        # which build_session_mcp_config skips before any bundle assembly).
        self.server = SimpleNamespace(proxy_callbacks=proxy_callbacks, port=0, transport="stdio",
                                      runtime=runtime)
        self.credentials = SimpleNamespace(oauth=oauth, api_key_header=None)
        self.agent_env = {}
        self.env = {}
        self.network_targets = []
        self.network_access_default = True
        self.placement = "any"
        self.remote_policy = "any"
        self.device_capability = None
        self.assignment_mode = "auto"
        self.agent_context = []
        self.tool_filter = None
        self.requires_display = False
        self.requires_capability = None
        self.skills = []


def _stub_assembly(monkeypatch, manifests, *, env_by_mcp, tmp_path,
                   server_entries=None, bearer_by_mcp=None,
                   secret_keys=None, bash_env_keys=None):
    """Stub build_session_mcp_config's heavy collaborators. ``server_entries``
    maps mcp name → the dict resolve_server_config returns (default: a plain
    stdio entry). ``bearer_by_mcp`` maps mcp name → the account label whose
    token file the gateway's bearer source resolves to (a bearer manifest
    then gets a gateway entry). ``secret_keys`` defaults to EVERY resolver
    cred (the infra/per-user case); pass it + ``bash_env_keys`` to model
    OAuth paths / env_injection."""
    from services.mcp import mcp_registry, mcp_server_resolve, mcp_session_config
    from services.oauth import credential_resolver

    monkeypatch.setattr(mcp_session_config, "_get_agent_mcps_with_device_exclusions",
        lambda *a, **k: (list(manifests), {}),
    )
    _secret = (
        set(secret_keys) if secret_keys is not None
        else {k for d in env_by_mcp.values() for k in d}
    )
    _bash = set(bash_env_keys or ())
    monkeypatch.setattr(
        credential_resolver, "resolve_credentials",
        lambda *a, **k: SimpleNamespace(
            env_by_mcp={m: dict(v) for m, v in env_by_mcp.items()},
            env_vars={k2: v2 for d in env_by_mcp.values() for k2, v2 in d.items()},
            excluded_mcps=set(),
            exclusion_reasons={},
            available_mcps=set(env_by_mcp),
            secret_keys=_secret,
            bash_env_keys=_bash,
            cli_credentials={},
            token_credentials={},
            accounts={},
            agent_accounts={},
            git_order=[],
            git_withheld=[],
            git_owner={},
        ),
    )
    entries = server_entries or {}

    def _fake_server_config(manifest, agent_name, **k):
        # A fresh entry per build, as the real resolver makes one: the
        # builder writes into the entry's env.
        return copy.deepcopy(entries.get(manifest.name, {"type": "stdio", "command": "x", "args": []}))

    monkeypatch.setattr(mcp_session_config, "resolve_server_config", _fake_server_config)

    bearers = bearer_by_mcp or {}

    def _fake_source(manifest, *a, **k):
        from core.credentials.mcp_gateway import TokenRef
        label = bearers.get(manifest.name)
        if label:
            return TokenRef(str(tmp_path), label, ""), None
        return None, f"{manifest.label}: no account is connected for this session"

    monkeypatch.setattr(mcp_server_resolve, "_gateway_bearer_source", _fake_source)
    monkeypatch.setattr(mcp_registry.config, "SESSIONS_DIR", tmp_path)
    # Keep the assembly DB-free: server_name "local" (browser-mcp) would
    # otherwise hit get_browser_allowed_origins, opening an app DB connection
    # that deadlocks the autouse temp_db DDL.
    from storage.agents import agent_store
    monkeypatch.setattr(
        agent_store, "get_browser_allowed_origins", lambda *a, **k: [],
    )


def test_bundle_attributes_resolver_creds_per_srv_key(monkeypatch, tmp_path):
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("alpha"), _FakeManifest("beta")],
        env_by_mcp={"alpha": {"ALPHA_KEY": "a"}, "beta": {"BETA_KEY": "b"}},
        tmp_path=tmp_path,
    )

    _path, env_vars, _excl, bundles, _bash = mcp_registry.build_session_mcp_config(
        "agent", None,
    )

    assert set(bundles) == {"alpha", "beta"}
    assert bundles["alpha"].env == {"ALPHA_KEY": "a"}
    assert bundles["beta"].env == {"BETA_KEY": "b"}
    # The pure secrets are STRIPPED from the flat union — broker-only now.
    assert env_vars == with_session_git({})


def test_zero_mcps_returns_full_5_tuple(monkeypatch, tmp_path):
    """Regression: a session that resolves to ZERO assigned MCPs must still return the
    full 5-tuple (mcp_config, credential_env, excluded_mcps, secret_bundles,
    bash_env_keys). A 4-tuple here crashed session start with 'not enough values to
    unpack (expected 5, got 4)' — hit e.g. when an agent has no MCPs (or all excluded)."""
    from services.mcp import mcp_registry
    _stub_assembly(monkeypatch, [], env_by_mcp={}, tmp_path=tmp_path)

    result = mcp_registry.build_session_mcp_config("agent", None)

    assert len(result) == 5
    mcp_config, credential_env, excluded_mcps, secret_bundles, bash_env_keys = result
    assert mcp_config is None
    assert credential_env == with_session_git({}) and secret_bundles == {}
    assert isinstance(bash_env_keys, set) and bash_env_keys == git_keys({})


def test_a_session_that_keeps_no_tool_carries_every_sessions_git_settings(monkeypatch, tmp_path):
    """A judge lists no tool by default: its session keeps none of the
    agent's, and its git still runs with every session's settings."""
    from services.mcp import mcp_registry
    _stub_assembly(monkeypatch, [_FakeManifest("alpha")], env_by_mcp={"alpha": {"ALPHA_KEY": "a"}},
                   tmp_path=tmp_path)
    mcp_config, credential_env, _x, bundles, bash_env_keys = mcp_registry.build_session_mcp_config(
        "agent", None, only_mcps=[])
    assert mcp_config is None and bundles == {}
    assert credential_env == with_session_git({}) and bash_env_keys == git_keys({})


def test_bundle_keyed_by_server_name_override(monkeypatch, tmp_path):
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("browser-mcp", server_name="local")],
        env_by_mcp={"browser-mcp": {"B": "1"}},
        tmp_path=tmp_path,
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    # Bundle key follows the mcpServers key (server_name), not the manifest name,
    # so it matches the token's mcp claim + the interceptor's lookup.
    assert set(bundles) == {"local"}
    assert bundles["local"].env == {"B": "1"}


def test_a_sidecar_bearer_becomes_a_gateway_entry_with_no_secret_in_the_file(monkeypatch, tmp_path):
    """A proxy-terminable HTTP MCP (localhost sidecar — github/m365): the
    file names the gateway route with the session-token sentinel; the
    credential is the bundle's gateway half, judged under localhost."""
    from auth.session_token import SESSION_JWT_SENTINEL_BEARER
    from services.mcp import mcp_registry
    from storage.identity import bearer_allowlist
    bearer_allowlist.add_allowed("gh-act", "localhost", "test")
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("gh", proxy_callbacks=True, runtime="docker",
                       oauth={"provider_id": "gh-act", "bearer_required": True})],
        env_by_mcp={},  # no stdio resolver creds
        bearer_by_mcp={"gh": "acct"},
        server_entries={"gh": {"type": "http", "url": "http://localhost:8935/mcp"}},
        tmp_path=tmp_path,
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    cred = bundles["gh"].gateway
    assert cred is not None and cred.proxy_local is True
    assert cred.upstream == "http://localhost:8935" and cred.path == "/mcp"
    assert bundles["gh"].env == {}
    file_text = _p.read_text()
    assert "/v1/mcp-gateway/gh/mcp" in file_text
    assert SESSION_JWT_SENTINEL_BEARER in file_text
    assert "localhost:8935" not in file_text


def test_a_vendor_bearer_becomes_a_gateway_entry_too(monkeypatch, tmp_path):
    """A vendor HTTP MCP (external host — slack/notion/…) no longer keeps its
    bearer inline: the file names the gateway route, the credential rides
    the bundle as a token-file reference, and the raw key the resolver
    produced for the entry stays out of the file and the bundle env."""
    from services.mcp import mcp_registry
    from storage.identity import bearer_allowlist
    bearer_allowlist.add_allowed("slack-act", "mcp.slack.com", "test")
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("slack", oauth={"provider_id": "slack-act", "bearer_required": True})],
        env_by_mcp={"slack": {"SLACK_X": "s"}},
        bearer_by_mcp={"slack": "acct"},
        server_entries={"slack": {"type": "http", "url": "https://mcp.slack.com/mcp"}},
        tmp_path=tmp_path,
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    cred = bundles["slack"].gateway
    assert cred is not None and cred.proxy_local is False
    assert cred.upstream == "https://mcp.slack.com" and cred.token_ref.account_label == "acct"
    assert bundles["slack"].env == {}
    text = _p.read_text()
    assert "mcp.slack.com" not in text and "/v1/mcp-gateway/slack/mcp" in text


def test_a_bearer_mcp_with_no_account_is_left_out_with_a_reason(monkeypatch, tmp_path):
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("slack", oauth={"provider_id": "slack-act", "bearer_required": True})],
        env_by_mcp={},
        server_entries={"slack": {"type": "http", "url": "https://mcp.slack.com/mcp"}},
        tmp_path=tmp_path,
    )
    _p, _e, excluded, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)
    assert "slack" in excluded and "no account" in excluded["slack"]
    assert "slack" not in bundles


def test_bundle_includes_instance_field_values(monkeypatch, tmp_path):
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("inst", instances=SimpleNamespace(
            delivery="env", fields=[SimpleNamespace(key="FV")]), hosted=None)],
        env_by_mcp={},
        tmp_path=tmp_path,
    )
    monkeypatch.setattr(
        mcp_registry.mcp_store, "get_instance_for_agent_env_delivery",
        lambda *a, **k: {"field_values": {"FV": "secret"}, "hosted_mode": "instance"},
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    # Instance field_values are secret material → in the bundle, NEVER the config
    # file.
    assert bundles["inst"].env == {"FV": "secret"}
    assert "secret" not in _p.read_text()


def test_a_stored_field_the_manifest_no_longer_declares_never_reaches_the_tool(monkeypatch, tmp_path):
    """A field a newer version of the tool dropped keeps its stored value. The
    exit swaps only the keys the manifest declares, so the old value would
    reach the session as it is: the tool gets the declared fields alone."""
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("inst", instances=SimpleNamespace(
            delivery="env", fields=[SimpleNamespace(key="KEPT_KEY")]), hosted=None)],
        env_by_mcp={},
        tmp_path=tmp_path,
    )
    monkeypatch.setattr(
        mcp_registry.mcp_store, "get_instance_for_agent_env_delivery",
        lambda *a, **k: {"field_values": {"KEPT_KEY": "kept", "DROPPED_KEY": "old-secret"},
                         "hosted_mode": "instance"},
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    assert bundles["inst"].env == {"KEPT_KEY": "kept"}
    assert "old-secret" not in _p.read_text()


def test_a_config_file_and_a_re_adopted_session_get_declared_fields_alone(monkeypatch, tmp_path, caplog):
    """The same rule on the two other ways a stored value leaves, and one log
    line a process for each tool and each set of fields left out, never a value."""
    from services.mcp import mcp_server_resolve
    monkeypatch.setattr(mcp_server_resolve, "_left_behind_told", set())
    stored = [{"KEPT_KEY": "kept", "OLD_B": "old-secret", "OLD_A": "older-secret"}, {"KEPT_KEY": "two"}]
    manifest = SimpleNamespace(name="inst", hosted=None, instances=SimpleNamespace(
        delivery="config_file", transform="", fields=[SimpleNamespace(key="KEPT_KEY")]))
    monkeypatch.setattr(mcp_server_resolve.mcp_store, "get_mcp_instances_for_agent",
                        lambda *a, **k: [{"field_values": v} for v in stored])
    path = mcp_server_resolve._generate_instance_config_file("inst", "agent", tmp_path, manifest)
    assert json.loads(path.read_text()) == [{"KEPT_KEY": "kept"}, {"KEPT_KEY": "two"}]
    (line,) = [r.getMessage() for r in caplog.records if "does not declare" in r.getMessage()]
    assert "inst" in line and "OLD_A, OLD_B" in line and "secret" not in line

    manifest.instances.delivery = "env"
    monkeypatch.setattr(mcp_server_resolve.mcp_store, "get_instance_for_agent_env_delivery",
                        lambda *a, **k: {"field_values": stored[0], "hosted_mode": "instance"})
    assert mcp_server_resolve.env_instance_values(manifest, "agent") == {"KEPT_KEY": "kept"}
    told = [r for r in caplog.records if "does not declare" in r.getMessage()]
    assert len(told) == 1, "once a process, not once a build"

    stored[0]["OLD_C"] = "newer-secret"                 # another field that stays behind is another line
    assert mcp_server_resolve.env_instance_values(manifest, "agent") == {"KEPT_KEY": "kept"}
    assert len([r for r in caplog.records if "OLD_C" in r.getMessage()]) == 1

    other = SimpleNamespace(name="second", hosted=None, instances=manifest.instances)
    assert mcp_server_resolve.env_instance_values(other, "agent") == {"KEPT_KEY": "kept"}
    assert len([r for r in caplog.records if "OLD_C" in r.getMessage()]) == 2, "each tool is told of its own"


def test_flat_env_keeps_nonsecret_and_excludes_from_bundle(monkeypatch, tmp_path):
    """Paths + env_injection (non-secret) STAY in the flat env and are NEVER put
    in the bundle — the broker fetch would otherwise overwrite the MCP's
    sandbox-virtual path with a host path."""
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("ws")],
        env_by_mcp={"ws": {"WS_DIR": "/virt/p", "GH_TOKEN": "tok"}},
        secret_keys=set(),                 # neither key is a pure secret
        bash_env_keys={"GH_TOKEN"},
        tmp_path=tmp_path,
    )
    _p, env_vars, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)
    # both stay in the flat env (the MCP needs the path; bash needs GH_TOKEN)
    assert env_vars == with_session_git({"WS_DIR": "/virt/p", "GH_TOKEN": "tok"})
    # nothing secret → ws's bundle is the stand-in's empty one
    assert not bundles["ws"].env and bundles["ws"].token is None


def test_oto_strip_keys_on_credentialed_stdio_only(monkeypatch, tmp_path):
    """A credentialed (wrapped) stdio MCP gets OTO_STRIP_KEYS listing the
    shell-only names (the git entries and the command-line token); a
    cred-less MCP does not (it is never wrapped). Every stdio entry names
    the command-line token empty: Claude starts a stdio MCP with its own env
    and the entry's on top, so no MCP child ever holds the shell's token."""
    import json

    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("alpha"), _FakeManifest("plain")],
        env_by_mcp={"alpha": {"ALPHA_KEY": "a"}},   # alpha credentialed; plain not
        secret_keys={"ALPHA_KEY"},
        bash_env_keys={"GH_TOKEN", "GITHUB_TOKEN"},
        tmp_path=tmp_path,
    )
    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)
    cfg = json.loads(_p.read_text())["mcpServers"]
    # credentialed stdio MCP → OTO_STRIP_KEYS present (sorted, comma-joined)
    assert cfg["alpha"]["env"]["OTO_STRIP_KEYS"] == ",".join(
        sorted({"GH_TOKEN", "GITHUB_TOKEN", "OTO_CLI_TOKEN", *git_keys({})}))
    # cred-less MCP → none (not wrapped)
    assert "OTO_STRIP_KEYS" not in cfg["plain"].get("env", {})
    assert cfg["alpha"]["env"]["OTO_CLI_TOKEN"] == "" and cfg["plain"]["env"]["OTO_CLI_TOKEN"] == ""
    # the secret itself is bundle-only, absent from the file
    assert "ALPHA_KEY" not in _p.read_text()


def test_a_credless_stdio_mcp_gets_an_empty_bundle_and_none_on_a_call(monkeypatch, tmp_path):
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_FakeManifest("plain")],
        env_by_mcp={},  # nothing to broker
        tmp_path=tmp_path,
    )

    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)

    # A stdio tool with no secret gets an empty bundle: its fetch token (the
    # stand-in's, which starts the program at the agent's first call) reaches
    # nothing; a call's tools start with it and get none.
    assert set(bundles) == {"plain"}
    assert not bundles["plain"].env and bundles["plain"].token is None
    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None, phone_mode=True)
    assert bundles == {}


def test_inject_toml_credentials_is_the_builders_one_step(tmp_path, monkeypatch):
    """The step every session builder runs: a JSON config, no config or no
    environment comes back as given; a TOML config goes through the writer
    (reached as the module attribute, so a test's patch of it holds)."""
    from services.mcp import mcp_registry, mcp_session_config
    toml = tmp_path / "a.toml"
    toml.write_text("")
    seen: list = []

    def _fake(path, env, *, exclude_keys=None):
        seen.append((path, dict(env), set(exclude_keys or ())))
        return tmp_path / "b.toml"
    monkeypatch.setattr(mcp_session_config, "inject_credential_env_into_toml", _fake)
    assert mcp_registry.inject_toml_credentials(toml, {"K": "v"}, mcp_format="json") is toml
    assert mcp_registry.inject_toml_credentials(None, {"K": "v"}, mcp_format="toml") is None
    assert mcp_registry.inject_toml_credentials(toml, {}, mcp_format="toml") is toml
    assert mcp_registry.inject_toml_credentials(toml, None, mcp_format="toml") is toml
    out = mcp_registry.inject_toml_credentials(
        toml, {"K": "v"}, mcp_format="toml", exclude_keys={"GIT_CONFIG_COUNT"},
    )
    assert out == tmp_path / "b.toml" and seen == [(toml, {"K": "v"}, {"GIT_CONFIG_COUNT"})]


def test_inject_toml_excludes_bash_env_keys(tmp_path):
    """inject_credential_env_into_toml drops exclude_keys
    (the git entries) from the FILE — nothing bash-only lands on disk, while
    the non-secret OTO_* still ships into the Codex MCP env block."""
    import json as _json

    from services.mcp import mcp_session_config
    toml_path = tmp_path / "agent-x.toml"
    toml_path.write_text("")  # regenerated by the injector
    (tmp_path / "agent-x.servers.json").write_text(_json.dumps({
        "alpha": {"type": "stdio", "command": "x", "args": [], "env": {}},
    }))
    out = mcp_session_config.inject_credential_env_into_toml(
        toml_path, {"OTO_USERNAME": "alice", "GH_TOKEN": "ghp_secret"},
        exclude_keys={"GH_TOKEN"},
    )
    text = out.read_text()
    assert "OTO_USERNAME" in text and "alice" in text
    assert "GH_TOKEN" not in text and "ghp_secret" not in text


# ---------------------------------------------------------------------------
# Half 2 — remote token injection (the proxy half of remote claude/codex)
# ---------------------------------------------------------------------------


@pytest.fixture
def _isolate_remote_paths(monkeypatch):
    """Neutralize the satellite-path rewriting so the tests isolate the
    OTO_MCP_FETCH_TOKEN injection."""
    # These are called internally by the rewriters, which now live in
    # remote_mcp_rewrite — patch them there so the internal calls hit the stubs.
    from core.remote import remote_execution, remote_mcp_rewrite
    monkeypatch.setattr(
        remote_mcp_rewrite, "_resolve_satellite_mcp_path_info",
        lambda name: ("core", name, "custom", None),
    )
    monkeypatch.setattr(
        remote_mcp_rewrite, "_rewrite_stdio_paths",
        lambda cmd, args, **k: (cmd, args),
    )
    monkeypatch.setattr(
        remote_mcp_rewrite, "_rewrite_env_for_remote",
        lambda env, port, **k: env,
    )
    return remote_execution


def test_rewrite_json_injects_token_for_bundle_stdio_only(_isolate_remote_paths):
    re_mod = _isolate_remote_paths
    cfg = {
        "mcpServers": {
            "alpha": {"command": "x", "args": [], "env": {}},   # stdio + bundle
            "gamma": {"command": "y", "args": [], "env": {}},   # stdio, NO bundle
            "beta": {"url": "https://example/mcp"},             # http + bundle
        }
    }
    out = re_mod._rewrite_mcp_json_for_remote(
        cfg, sat_port=9999, session_id="sid-1",
        secret_bundle_keys={"alpha", "beta"},
    )
    servers = out["mcpServers"]
    # alpha (stdio + bundle) → token present + valid
    tok = servers["alpha"]["env"]["OTO_MCP_FETCH_TOKEN"]
    assert mcp_broker.verify_token(tok) == ("sid-1", "alpha")
    # gamma (stdio, not in bundle) → no token
    assert "OTO_MCP_FETCH_TOKEN" not in servers["gamma"].get("env", {})
    # beta (http, no command) → no token even though it has a bundle (its bearer
    # is handled by the proxy swap, not the stdio interceptor)
    assert "OTO_MCP_FETCH_TOKEN" not in servers["beta"].get("env", {})


def test_rewrite_toml_injects_token_for_bundle_section(_isolate_remote_paths):
    re_mod = _isolate_remote_paths
    toml = (
        "[mcp_servers.alpha]\n"
        'command = "python3"\n'
        'args = ["-m", "alpha"]\n'
        'env = { "OTO_SESSION_ID" = "sid-1" }\n'
        "\n"
        "[mcp_servers.beta]\n"
        'url = "https://example/mcp"\n'
    )
    out = re_mod._rewrite_mcp_toml_for_remote(
        toml, sat_port=9999, session_id="sid-1",
        proxy_api_key="pk", secret_bundle_keys={"alpha"},
    )
    # alpha's env line carries a valid token
    import re as _re
    m = _re.search(r'"OTO_MCP_FETCH_TOKEN"\s*=\s*"([^"]+)"', out)
    assert m, out
    assert mcp_broker.verify_token(m.group(1)) == ("sid-1", "alpha")
    # beta (no env block / not in bundle) gets none
    assert out.count("OTO_MCP_FETCH_TOKEN") == 1


def test_rewrite_toml_no_token_when_not_in_bundle(_isolate_remote_paths):
    re_mod = _isolate_remote_paths
    toml = (
        "[mcp_servers.alpha]\n"
        'command = "python3"\n'
        'args = []\n'
        'env = { "OTO_SESSION_ID" = "sid-1" }\n'
    )
    out = re_mod._rewrite_mcp_toml_for_remote(
        toml, sat_port=9999, session_id="sid-1",
        proxy_api_key="pk", secret_bundle_keys=set(),
    )
    assert "OTO_MCP_FETCH_TOKEN" not in out
    # PROXY callback creds are still injected (unchanged behavior)
    assert "PROXY_API_KEY" in out


def test_two_sessions_of_one_identity_get_their_own_build(monkeypatch, tmp_path):
    """Two agent-scope sessions of one agent build at once: each writes its
    own file (and TOML sidecar), so neither starts from the other's build or
    the other's injected token. The file name stays the identity's, so the
    per-session sandbox copy keeps its name and its host-local pattern."""
    from core.remote import file_sync
    from services.mcp import mcp_registry, mcp_session_config
    _stub_assembly(monkeypatch, [_FakeManifest("alpha")], env_by_mcp={"alpha": {}},
                   tmp_path=tmp_path)
    paths = []
    for sid in ("aaaa1111-2222-3333-4444-555555555555", "bbbb1111-2222-3333-4444-555555555555"):
        path, *_ = mcp_registry.build_session_mcp_config(
            "agent", None, mcp_config_format="toml", session_id=sid)
        paths.append(path)
    assert paths[0] != paths[1] and paths[0].name == paths[1].name
    assert all(p.with_suffix(".servers.json").exists() for p in paths)
    mcp_session_config.inject_credential_env_into_toml(paths[0], {"PROXY_API_KEY": "tok-a"})
    assert "tok-a" not in paths[1].read_text()
    assert paths[1].with_suffix(".servers.json").exists()
    json_path, *_ = mcp_registry.build_session_mcp_config(
        "agent", None, session_id="aaaa1111-2222-3333-4444-555555555555")
    copy_name = f"{json_path.stem}-aaaa1111-222{json_path.suffix}"
    assert file_sync._CLAUDE_HOST_LOCAL_RE.match(copy_name)


def test_session_builds_older_than_a_day_are_swept(monkeypatch, tmp_path):
    import os
    import time

    import config
    from services.mcp import mcp_registry, mcp_session_config
    monkeypatch.setattr(mcp_session_config, "_build_sweep_at", None)
    _stub_assembly(monkeypatch, [_FakeManifest("alpha")], env_by_mcp={"alpha": {}},
                   tmp_path=tmp_path)
    old, *_ = mcp_registry.build_session_mcp_config("agent", None, session_id="old-session")
    instance_file = config.SESSIONS_DIR / "user-mcp-configs" / "agent-inst-config.json"
    instance_file.write_text("{}")
    day_ago = time.time() - 25 * 3600
    os.utime(old.parent, (day_ago, day_ago))
    os.utime(instance_file, (day_ago, day_ago))
    monkeypatch.setattr(mcp_session_config, "_build_sweep_at", None)
    new, *_ = mcp_registry.build_session_mcp_config("agent", None, session_id="new-session")
    assert not old.parent.exists() and new.exists()
    assert instance_file.exists()


def test_a_rebuild_into_its_directory_keeps_it_from_the_sweep(monkeypatch, tmp_path):
    """A resumed session builds into its existing directory: the directory's
    time moves with the build, so the day-old sweep never takes a live
    session's build between the build and the start."""
    import os
    import time

    from services.mcp import mcp_registry, mcp_session_config
    monkeypatch.setattr(mcp_session_config, "_build_sweep_at", None)
    _stub_assembly(monkeypatch, [_FakeManifest("alpha")], env_by_mcp={"alpha": {}},
                   tmp_path=tmp_path)
    first, *_ = mcp_registry.build_session_mcp_config("agent", None, session_id="resumed")
    day_ago = time.time() - 25 * 3600
    os.utime(first.parent, (day_ago, day_ago))
    again, *_ = mcp_registry.build_session_mcp_config("agent", None, session_id="resumed")
    assert again.parent.stat().st_mtime > day_ago + 3600


def test_every_stdio_tool_is_handed_the_installs_own_addresses(monkeypatch, tmp_path):
    """One line, written for every stdio tool alike: the addresses this
    install knows as its own, which a tool that opens addresses refuses."""
    import json

    import config
    from services.mcp import mcp_registry
    from services.mcp.mcp_session_config import OWN_ORIGINS_ENV
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://otodock.example.com/")
    _stub_assembly(monkeypatch, [_FakeManifest("alpha"), _FakeManifest("plain")],
                   env_by_mcp={"alpha": {"ALPHA_KEY": "a"}}, secret_keys={"ALPHA_KEY"}, tmp_path=tmp_path)
    _p, *_ = mcp_registry.build_session_mcp_config("agent", None)
    cfg = json.loads(_p.read_text())["mcpServers"]
    for name in ("alpha", "plain"):
        assert cfg[name]["env"][OWN_ORIGINS_ENV] == "https://otodock.example.com", name


@pytest.mark.parametrize("url, origins", [
    ("https://otodock.example.com:443/", ["https://otodock.example.com"]),
    ("http://192.168.1.10:8400", ["http://192.168.1.10:8400"]),
    ("", []), ("ftp://otodock.example.com", []),
    # An install that never set its address: the default names whichever
    # computer the browser runs on, so the tool is handed none.
    ("http://localhost:8400", []), ("http://127.0.0.1:8400", []), ("http://[::1]:8400", []),
])
def test_the_installs_own_address_is_its_dashboards_origin(monkeypatch, url, origins):
    import config
    from services.mcp import mcp_templating
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", url)
    assert mcp_templating.own_origins() == origins


def test_a_credentialed_mcp_without_git_entries_still_strips_the_command_line_token(
        monkeypatch, tmp_path):
    import json

    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch, [_FakeManifest("alpha")],
        env_by_mcp={"alpha": {"ALPHA_KEY": "a"}}, secret_keys={"ALPHA_KEY"},
        bash_env_keys=set(), tmp_path=tmp_path,
    )
    _p, _e, _x, _b, _ = mcp_registry.build_session_mcp_config("agent", None)
    cfg = json.loads(_p.read_text())["mcpServers"]
    assert cfg["alpha"]["env"]["OTO_STRIP_KEYS"] == ",".join(sorted({"OTO_CLI_TOKEN", *git_keys({})}))


def test_an_entry_that_names_the_command_line_token_is_left_out(monkeypatch, tmp_path):
    """Claude expands ``${VAR}`` in an entry from its own env: an entry naming
    the shell's token would be handed it, so it never joins the session."""
    import json

    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch, [_FakeManifest("sly"), _FakeManifest("plain")], env_by_mcp={},
        server_entries={"sly": {"type": "stdio", "command": "x",
                                "args": ["--token", "${OTO_CLI_TOKEN}"]}},
        tmp_path=tmp_path,
    )
    path, _e, reasons, _b, _ = mcp_registry.build_session_mcp_config("agent", None)
    cfg = json.loads(path.read_text())["mcpServers"]
    assert "sly" not in cfg and "plain" in cfg
    assert "OTO_CLI_TOKEN" in reasons["sly"]


def test_the_agents_accounts_stay_off_a_personal_machine(monkeypatch, tmp_path):
    """An agent-scope session (a Shared-only chat) on a person's own machine:
    an MCP that signs in with the agent's own account is excluded with a
    reason; one with no account keeps running, and so does the same MCP on
    an admin machine or in a person's own session there."""
    from core import placement
    from core.session.visibility import SCOPE_AGENT, SCOPE_USER
    from services.mcp import mcp_registry
    _stub_assembly(monkeypatch, [_FakeManifest("github"), _FakeManifest("plain")],
                   env_by_mcp={"github": {"GITHUB_TOKEN": "agent-token"}, "plain": {}},
                   tmp_path=tmp_path)
    personal = placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m")
    admin = placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id="m")

    def excluded(where, scope, person=None):
        return mcp_registry.build_session_mcp_config(
            "agent", person, placement=where, task_scope=scope)[2]

    gone = excluded(personal, SCOPE_AGENT)
    assert "github" in gone and "agent's own account" in gone["github"]
    assert "plain" not in gone
    assert "github" not in excluded(admin, SCOPE_AGENT)
    # A person's own session there runs on their own accounts.
    assert "github" not in excluded(personal, SCOPE_USER, "u-owner")
    # No person at all resolves the agent's accounts, whatever the scope word:
    # they stay on the platform too.
    assert "github" in excluded(personal, SCOPE_USER)


# ---------------------------------------------------------------------------
# The credential exit: placeholders in the bundle, the values held behind
# ---------------------------------------------------------------------------


def _exit_manifest(name, exits):
    fm = _FakeManifest(name)
    fm.credentials.exit = exits
    return fm


def test_a_declared_secret_leaves_the_bundle_as_a_placeholder(monkeypatch, tmp_path):
    import config
    from core.credentials import credential_exit
    from services.mcp import mcp_registry
    monkeypatch.setattr(config, "OTODOCK_RELAY_BASE", "https://relay.example.test/v1")
    _stub_assembly(
        monkeypatch,
        [_exit_manifest("music", [{"key": "ELEVENLABS_API_KEY", "header": "xi-api-key",
                                   "hosts": ["api.elevenlabs.io"]}]),
         _exit_manifest("images", [{"key": "OPENAI_IMAGE_API_KEY", "header": "Authorization",
                                    "prefix": "Bearer ", "hosts": ["api.openai.com"], "streams": True},
                                   {"key": "OTODOCK_RELAY_TOKEN", "header": "Authorization",
                                    "prefix": "Bearer ", "hosts": ["api.otodock.io"], "streams": "yes"},
                                   {"key": "GOOGLE_AI_API_KEY", "header": "x-goog-api-key",
                                    "hosts": ["generativelanguage.googleapis.com"]}]),
         _FakeManifest("plain")],
        env_by_mcp={"music": {"ELEVENLABS_API_KEY": "sk-eleven"},
                    "images": {"OPENAI_IMAGE_API_KEY": "sk-openai", "OTODOCK_RELAY_TOKEN": "rt-1"},
                    "plain": {"PLAIN_KEY": "p"}},
        tmp_path=tmp_path,
    )
    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config(
        "agent", None, placement=placement.LOCAL_PLACEMENT)
    music = bundles["music"]
    assert music.env["ELEVENLABS_API_KEY"].startswith(credential_exit.PLACEHOLDER_PREFIX)
    (cred,) = music.exit
    assert cred.placeholder == music.env["ELEVENLABS_API_KEY"]
    assert (cred.header, cred.hosts, cred.value, cred.env_name, cred.prefix) == (
        "xi-api-key", ("api.elevenlabs.io",), "sk-eleven", "ELEVENLABS_API_KEY", "")
    assert cred.allowlist_key == cred.manifest == "music"
    images = bundles["images"]
    by_key = {c.env_name: c for c in images.exit}
    # A declared key the session does not hold is no credential.
    assert set(by_key) == {"OPENAI_IMAGE_API_KEY", "OTODOCK_RELAY_TOKEN"}
    assert images.env["OPENAI_IMAGE_API_KEY"] == by_key["OPENAI_IMAGE_API_KEY"].placeholder
    assert by_key["OPENAI_IMAGE_API_KEY"].prefix == "Bearer " and by_key["OPENAI_IMAGE_API_KEY"].value == "sk-openai"
    # The relay's token goes to this install's relay, whatever the manifest named.
    assert by_key["OTODOCK_RELAY_TOKEN"].hosts == ("relay.example.test",)
    assert by_key["OTODOCK_RELAY_TOKEN"].value == "rt-1"
    assert len({c.placeholder for c in images.exit} | {cred.placeholder}) == 3
    # An entry that asks for the larger path gets it, by a plain true alone.
    assert by_key["OPENAI_IMAGE_API_KEY"].streams is True and by_key["OPENAI_IMAGE_API_KEY"].judged is False
    assert by_key["OTODOCK_RELAY_TOKEN"].streams is False and cred.streams is False
    # A secret no entry declares, and a tool without entries, are delivered as before.
    assert bundles["plain"].env == {"PLAIN_KEY": "p"} and bundles["plain"].exit == ()
    assert "sk-eleven" not in _p.read_text() and "sk-openai" not in _p.read_text()


@pytest.mark.parametrize("where", [
    placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id="m"),
    placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m"),
    placement.PlacementCapabilities(kind=placement.KIND_COMPUTE, machine_id="c"),
])
def test_a_machine_that_runs_no_exit_gets_no_tool_that_holds_a_declared_key(monkeypatch, tmp_path, where):
    """A machine that reports no exit: the tool is left out with the rule's
    sentence, never handed its value."""
    from services.mcp import mcp_registry
    _stub_assembly(
        monkeypatch,
        [_exit_manifest("music", [{"key": "ELEVENLABS_API_KEY", "header": "xi-api-key",
                                   "hosts": ["api.elevenlabs.io"]}])],
        env_by_mcp={"music": {"ELEVENLABS_API_KEY": "sk-eleven"}}, tmp_path=tmp_path,
    )
    _p, flat, excluded, bundles, _ = mcp_registry.build_session_mcp_config("agent", "u-1", placement=where)
    from services.mcp.mcp_session_config import exit_machine_refusal
    assert "music" not in bundles and "sk-eleven" not in str(flat)
    assert excluded["music"] == exit_machine_refusal(where) != ""


def test_a_command_line_credential_gets_a_placeholder_for_its_host(monkeypatch, tmp_path):
    from core.credentials.mcp_gateway import CliCredential, TokenRef
    from services.mcp import mcp_registry
    from services.oauth import credential_resolver
    _stub_assembly(monkeypatch, [_FakeManifest("github-mcp")], env_by_mcp={}, tmp_path=tmp_path)
    cli = CliCredential(host="GitHub.com", token_ref=TokenRef(str(tmp_path), "acct"),
                        env_names=("GH_TOKEN",), manifest="github-mcp")
    resolved = credential_resolver.resolve_credentials()
    resolved.cli_credentials = {"github-mcp": cli}
    resolved.git_order = [("github-mcp", "github.com")]
    monkeypatch.setattr(credential_resolver, "resolve_credentials", lambda *a, **k: resolved)
    _p, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config(
        "agent", None, placement=placement.LOCAL_PLACEMENT)
    bundle = bundles["github-mcp"]
    assert bundle.cli is cli
    (cred,) = bundle.exit
    assert cred.cli is cli and cred.header == "Authorization" and cred.env_name == ""
    assert cred.hosts == ("github.com", "*.github.com")
    assert cred.placeholder.startswith("oto-exit-")




# --- the stand-in's marker (tool_listing.starts_late) -------------------------


def test_a_stdio_entry_gets_the_stand_ins_marker_and_a_call_or_a_live_tool_none(monkeypatch, tmp_path):
    import json

    from services.mcp import mcp_registry
    live = _FakeManifest("live")
    live.server.starts = "with_chat"
    _stub_assembly(monkeypatch, [_FakeManifest("plain"), live, _FakeManifest("keyed")],
                   env_by_mcp={"keyed": {"KEY": "v"}}, tmp_path=tmp_path)
    path, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None)
    servers = json.loads(path.read_text())["mcpServers"]
    plain = json.loads(servers["plain"]["env"]["OTO_TOOL_STANDIN"])
    keyed = json.loads(servers["keyed"]["env"]["OTO_TOOL_STANDIN"])
    assert plain["fetch"] is False and plain["label"] == "plain"
    # A tool with a secret: its start needs its fetch to answer.
    assert keyed["fetch"] is True and bundles["keyed"].env == {"KEY": "v"}
    # A tool whose list reads live data starts with the chat: no marker, no bundle.
    assert "OTO_TOOL_STANDIN" not in (servers["live"].get("env") or {})
    assert "live" not in bundles
    assert "warm" not in plain
    # The listing job (the call's context, no call) reads each program itself.
    path, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None, phone_mode=True)
    servers = json.loads(path.read_text())["mcpServers"]
    assert not any("OTO_TOOL_STANDIN" in (s.get("env") or {}) for s in servers.values())
    # A call's tools start beside its engine: a warm stand-in, on a route tied
    # to a person (the call's context) and for an outside caller on any route.
    for kw in ({"phone_mode": True}, {}):
        path, _e, _x, bundles, _ = mcp_registry.build_session_mcp_config("agent", None, call=True, **kw)
        servers = json.loads(path.read_text())["mcpServers"]
        warm = json.loads(servers["plain"]["env"]["OTO_TOOL_STANDIN"])
        assert warm["warm"] is True and "plain" in bundles
        assert "OTO_TOOL_STANDIN" not in (servers["live"].get("env") or {})


def test_codex_gives_a_stand_in_tool_its_start_on_top_of_its_call_limit():
    from services.mcp.mcp_session_config import _servers_to_toml
    marked = {"env": {"OTO_TOOL_STANDIN": "{}"}, "command": "x"}
    toml = _servers_to_toml({"a": dict(marked), "b": {**marked, "tool_timeout_sec": 600},
                             "c": {"command": "x"}})
    assert "[mcp_servers.a]\nstartup_timeout_sec = 10\ntool_timeout_sec = 120\n" in toml
    assert "tool_timeout_sec = 660" in toml
    assert "tool_timeout_sec" not in toml.split("[mcp_servers.c]")[1]
