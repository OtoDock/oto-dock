"""Tests for the ``credentials.oauth.env_injection`` manifest field and the
resolver path that emits its env vars.

Two surfaces:

* **Validator** — ``services/mcp_registry._validate_oauth_services``
  must accept a non-empty list of valid POSIX env-var names and reject
  empty lists, invalid names, and duplicates. Pure logic, no DB.

* **Resolver** — ``services/credential_resolver._resolve_oauth_mcp``
  must read the bound account's token file and populate each declared
  env var with the canonical ``access_token``. Works for both
  ``bearer_required: true`` MCPs (returns env-vars only) and stdio MCPs
  that read their token from the environment. The DB / token-file pieces
  are stubbed via monkeypatch so the test focuses on the resolver branch.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.mcp.mcp_registry import _validate_oauth_services as _strict_validate
from services.oauth import credential_resolver
from tests._git_env import git_keys


def _validate(raw, mcp_name="any"):
    """Wrapper that injects required fields so tests focus on env_injection."""
    if isinstance(raw, dict):
        if "provider_id" not in raw and "provider" not in raw:
            raw = {**raw, "provider_id": "github"}
        if "flows" not in raw:
            raw = {**raw, "flows": ["authorization_code"]}
    return _strict_validate(raw, mcp_name)


# ═══════════════════════════════════════════════════════════════════════════
# Validator — happy path
# ═══════════════════════════════════════════════════════════════════════════


class TestValidatorAccepts:
    def test_single_env_var(self):
        _validate({"env_injection": ["GH_TOKEN"]})

    def test_multiple_env_vars(self):
        _validate({"env_injection": ["GH_TOKEN", "GITHUB_TOKEN"]})

    def test_underscore_prefixed_name(self):
        _validate({"env_injection": ["_PRIVATE_TOKEN"]})

    def test_alphanumeric_names(self):
        _validate({"env_injection": ["OAUTH_TOKEN_V2", "X_API_KEY_3"]})

    def test_absent_field_is_fine(self):
        # env_injection is optional; omitting it must not raise.
        _validate({})

    def test_git_credential_helper_accepted(self):
        _validate({"git_credential_helper": {
            "host": "github.com", "helper": "!gh auth git-credential",
        }})


# ═══════════════════════════════════════════════════════════════════════════
# Validator — rejection paths
# ═══════════════════════════════════════════════════════════════════════════


class TestValidatorRejects:
    def test_not_a_list(self):
        with pytest.raises(ValueError, match="env_injection"):
            _validate({"env_injection": "GH_TOKEN"})

    def test_empty_list(self):
        with pytest.raises(ValueError, match="non-empty list"):
            _validate({"env_injection": []})

    def test_empty_string_element(self):
        with pytest.raises(ValueError, match="non-empty string"):
            _validate({"env_injection": [""]})

    def test_lowercase_name_rejected(self):
        with pytest.raises(ValueError, match="POSIX env-var name"):
            _validate({"env_injection": ["lowercase"]})

    def test_starts_with_digit_rejected(self):
        with pytest.raises(ValueError, match="POSIX env-var name"):
            _validate({"env_injection": ["1BAD"]})

    def test_hyphen_in_name_rejected(self):
        with pytest.raises(ValueError, match="POSIX env-var name"):
            _validate({"env_injection": ["GH-TOKEN"]})

    def test_dot_in_name_rejected(self):
        with pytest.raises(ValueError, match="POSIX env-var name"):
            _validate({"env_injection": ["GH.TOKEN"]})

    def test_duplicate_names_rejected(self):
        with pytest.raises(ValueError, match="duplicate"):
            _validate({"env_injection": ["GH_TOKEN", "GH_TOKEN"]})

    def test_non_string_element(self):
        with pytest.raises(ValueError, match="non-empty string"):
            _validate({"env_injection": [123]})

    def test_git_credential_helper_not_object_rejected(self):
        with pytest.raises(ValueError, match="git_credential_helper"):
            _validate({"git_credential_helper": "github.com"})

    def test_git_credential_helper_missing_field_rejected(self):
        with pytest.raises(ValueError, match="git_credential_helper.helper"):
            _validate({"git_credential_helper": {"host": "github.com"}})


# ═══════════════════════════════════════════════════════════════════════════
# Resolver — env_injection emission
# ═══════════════════════════════════════════════════════════════════════════


def _build_manifest(
    env_injection, *, bearer_required=True, git_credential_helper=None,
):
    """Build the minimal manifest shape `_resolve_oauth_mcp` walks."""
    oauth = {
        "provider_id": "github",
        "bearer_required": bearer_required,
    }
    if env_injection is not None:
        oauth["env_injection"] = env_injection
    if git_credential_helper is not None:
        oauth["git_credential_helper"] = git_credential_helper
    credentials = SimpleNamespace(oauth=oauth)
    return SimpleNamespace(credentials=credentials)


def _write_token_file(tmp_path: Path, account_label: str, access_token: str) -> Path:
    token = {
        "provider": "github",
        "account_id": account_label,
        "access_token": access_token,
        "expires_at": "2099-01-01T00:00:00Z",
    }
    f = tmp_path / f"{account_label}.json"
    f.write_text(json.dumps(token))
    return f


@pytest.fixture
def patch_resolver(monkeypatch, tmp_path):
    """Wire the resolver's collaborators so tests can drive it directly.

    Stubs:
      * `mcp_registry.get_manifest` returns the manifest the test passes via
        the `set_manifest` helper.
      * `task_store.get_username_by_sub` returns a fixed username for any sub.
      * `pick_account` returns "primary".
      * `oauth_account_store.get_token_dir` returns the per-test tmp dir.

    Yields a `Ctx` dataclass with `set_manifest()` + tmp_path so tests can
    write token files and swap manifests per-case.
    """
    holder: dict = {"manifest": None}

    def fake_get_manifest(mcp_name):
        return holder["manifest"]

    def fake_get_token_dir(username="", *, provider_id=""):
        return tmp_path

    monkeypatch.setattr(
        "services.mcp.mcp_registry.get_manifest", fake_get_manifest,
    )
    monkeypatch.setattr(
        "services.oauth.oauth_account_store.get_token_dir", fake_get_token_dir,
    )
    monkeypatch.setattr(
        credential_resolver, "pick_account",
        lambda mcp, agent, *, user_sub="", only_owner=None: credential_resolver.AccountRef(
            label="primary", owner_sub=user_sub,
        ),
    )
    monkeypatch.setattr(
        "storage.database.get_username_by_sub", lambda sub: "alice",
    )

    return SimpleNamespace(
        token_dir=tmp_path,
        set_manifest=lambda m: holder.update(manifest=m),
    )


_GH_HELPER = {"host": "github.com", "helper": "!gh auth git-credential"}


class TestResolverEmitsEnvVars:
    def test_env_injection_alone_places_no_token_in_the_env(self, patch_resolver):
        """The names a manifest lists are what the command wrapper sets on
        the real command's own process; the session's environment never
        receives the token (the second private report's finding)."""
        patch_resolver.set_manifest(_build_manifest(["GH_TOKEN", "GITHUB_TOKEN"]))
        _write_token_file(patch_resolver.token_dir, "primary", "ghp_user_token_xyz")

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub="user-sub-1",
            task_scope="user",
            agent_name="dev-agent",
        )

        assert result == {}

    def test_service_scope_records_the_bound_accounts_credential_by_reference(self, patch_resolver):
        """Agent scope (no user_sub) resolves the service account: the git
        entries name the platform's helper and the broker half carries the
        token file by reference, never the value."""
        patch_resolver.set_manifest(_build_manifest(["GH_TOKEN"], git_credential_helper=_GH_HELPER))
        _write_token_file(patch_resolver.token_dir, "primary", "ghp_service_token")
        cli: dict = {}

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub=None,
            task_scope="agent",
            agent_name="dev-agent",
            cli_credentials=cli,
        )

        assert "ghp_service_token" not in json.dumps(result)
        assert result["GIT_CONFIG_VALUE_1"] == credential_resolver.PLATFORM_GIT_HELPER
        cred = cli["github-mcp"]
        assert cred.host == "github.com" and cred.env_names == ("GH_TOKEN",)
        assert cred.manifest == "github-mcp" and cred.username == "x-access-token"
        assert cred.token_ref.token_dir == str(patch_resolver.token_dir)
        assert cred.token_ref.account_label == "primary"

    def test_no_env_injection_returns_empty_for_bearer(self, patch_resolver):
        """Bearer-required MCP without env_injection still resolves but
        emits no env vars — the bearer-header injector handles auth."""
        patch_resolver.set_manifest(_build_manifest(None))
        _write_token_file(patch_resolver.token_dir, "primary", "ghp_token")

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub="user-sub-1",
            task_scope="user",
            agent_name="dev-agent",
        )

        assert result == {}

    def test_no_token_file_returns_none(self, patch_resolver):
        """Even with env_injection declared, missing token file = excluded."""
        patch_resolver.set_manifest(_build_manifest(["GH_TOKEN"]))
        # Deliberately do NOT write a token file.

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub="user-sub-1",
            task_scope="user",
            agent_name="dev-agent",
        )

        assert result is None

    def test_empty_access_token_delivers_nothing(self, patch_resolver):
        """Token file with no access_token = no git entries and no broker
        half (rare — only if writeback corrupted the file)."""
        patch_resolver.set_manifest(_build_manifest(["GH_TOKEN"], git_credential_helper=_GH_HELPER))
        # Token file present but access_token missing.
        f = patch_resolver.token_dir / "primary.json"
        f.write_text(json.dumps({"provider": "github", "account_id": "primary"}))
        cli: dict = {}

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub="user-sub-1",
            task_scope="user",
            agent_name="dev-agent",
            cli_credentials=cli,
        )

        assert result == {} and cli == {}


class TestResolverEmitsGitCredentialHelper:
    def test_git_credential_helper_wires_git_config(self, patch_resolver):
        """git_credential_helper → GIT_CONFIG_* pointing git at the
        platform's credential helper (the manifest's own helper string is
        accepted and not read); no token anywhere in the answer."""
        patch_resolver.set_manifest(_build_manifest(["GH_TOKEN"], git_credential_helper=_GH_HELPER))
        _write_token_file(patch_resolver.token_dir, "primary", "ghp_tok")
        cli: dict = {}

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="github-mcp",
            cred_type_info={"oauth": {}},
            user_sub="user-sub-1",
            task_scope="user",
            agent_name="dev-agent",
            cli_credentials=cli,
        )

        assert "GH_TOKEN" not in result and "ghp_tok" not in json.dumps(result)
        # Two entries: an empty RESET then our helper — so an interactive system
        # helper (Windows Git Credential Manager) can't win over the token one.
        assert result["GIT_CONFIG_COUNT"] == "2"
        assert result["GIT_CONFIG_KEY_0"] == "credential.https://github.com.helper"
        assert result["GIT_CONFIG_VALUE_0"] == ""
        assert result["GIT_CONFIG_KEY_1"] == "credential.https://github.com.helper"
        assert result["GIT_CONFIG_VALUE_1"] == credential_resolver.PLATFORM_GIT_HELPER
        assert "gh auth git-credential" not in result["GIT_CONFIG_VALUE_1"]
        # The helper the entries name is the script every config dir carries,
        # run by the interpreter and from the dir each spawn path names.
        from core.sandbox.session_config_dir import HOOK_SCRIPTS
        assert "credential_helper.py" in HOOK_SCRIPTS
        assert result["GIT_CONFIG_VALUE_1"].startswith('!"$OTO_HOOK_PY" -I "$OTO_HOOKS_DIR/credential_helper.py"')
        assert cli["github-mcp"].host == "github.com"

    def test_cli_token_env_gives_a_step_the_token_and_the_manifests_helper(
        self, patch_resolver, monkeypatch,
    ):
        """An app step's script has no helper beside it: it receives the
        names with the token and the manifest's own git helper entries, for
        the MCPs enabled on the local placement, where a step runs; one
        enabled on a paired machine alone gives it nothing."""
        from core import placement
        manifest = _build_manifest(["GH_TOKEN", "GITHUB_TOKEN"], git_credential_helper=_GH_HELPER)
        manifest.name = "github-mcp"
        patch_resolver.set_manifest(manifest)
        _write_token_file(patch_resolver.token_dir, "primary", "ghp_step")
        asked: list = []

        def _local_mcps(agent, *, placement=None):
            asked.append(placement)
            return [manifest] if placement == self_placement.LOCAL_PLACEMENT else []
        self_placement = placement
        monkeypatch.setattr("services.mcp.mcp_registry.get_agent_mcps", _local_mcps)
        monkeypatch.setattr(
            "services.mcp.mcp_registry.get_agent_mcps_all_placements",
            lambda agent: pytest.fail("a step never walks the other placements"),
        )

        env = credential_resolver.cli_token_env(
            "dev-agent", "user-sub-1", task_scope="user", providers=["github"],
        )

        assert env["GH_TOKEN"] == env["GITHUB_TOKEN"] == "ghp_step"
        assert env["GIT_CONFIG_VALUE_1"] == "!gh auth git-credential"
        assert asked == [placement.LOCAL_PLACEMENT]
        assert credential_resolver.cli_token_env(
            "dev-agent", "user-sub-1", task_scope="user", providers=["slack"],
        ) == {}


# ═══════════════════════════════════════════════════════════════════════════
# mcp_env_injection — token into the MCP SERVER subprocess env (notion)
# ═══════════════════════════════════════════════════════════════════════════


def _build_mcp_env_manifest(
    mcp_env, *, bearer_required=False, env_injection=None, name="notion-mcp",
):
    """Manifest shape for token-via-env MCPs (notion: official stdio server)."""
    oauth = {"provider_id": "notion", "bearer_required": bearer_required}
    if mcp_env is not None:
        oauth["mcp_env_injection"] = mcp_env
    if env_injection is not None:
        oauth["env_injection"] = env_injection
    m = SimpleNamespace(credentials=SimpleNamespace(oauth=oauth))
    m.name = name
    return m


class TestValidatorMcpEnvInjection:
    def test_accepts_single(self):
        _validate({"mcp_env_injection": ["NOTION_TOKEN"]})

    def test_rejects_bad_name(self):
        with pytest.raises(ValueError, match="mcp_env_injection"):
            _validate({"mcp_env_injection": ["lowercase"]})

    def test_rejects_duplicates(self):
        with pytest.raises(ValueError, match="duplicate"):
            _validate({"mcp_env_injection": ["NOTION_TOKEN", "NOTION_TOKEN"]})

    def test_rejects_empty_list(self):
        with pytest.raises(ValueError, match="non-empty list"):
            _validate({"mcp_env_injection": []})


class TestResolverMcpEnvInjection:
    def test_stdio_no_credentials_dir_token_via_env(self, patch_resolver, monkeypatch):
        """notion shape: stdio, no credentials_dir, no bearer — the
        mcp_env_injection vars ARE the credential delivery."""
        patch_resolver.set_manifest(_build_mcp_env_manifest(["NOTION_TOKEN"]))
        _write_token_file(patch_resolver.token_dir, "primary", "ntn_secret_1")

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="notion-mcp", cred_type_info={"oauth": {}},
            user_sub="user-sub-1", task_scope="user", agent_name="dev-agent",
        )
        assert result == {"NOTION_TOKEN": "ntn_secret_1"}

    def test_bash_only_injection_without_dirs_stays_disconnected(
        self, patch_resolver, monkeypatch,
    ):
        """Pre-existing behavior preserved: env_injection alone (no
        credentials_dir, no bearer, no mcp_env_injection) does NOT make an
        MCP 'connected'."""
        patch_resolver.set_manifest(
            _build_mcp_env_manifest(None, env_injection=["SOME_TOKEN"]),
        )
        _write_token_file(patch_resolver.token_dir, "primary", "tok")

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="x-mcp", cred_type_info={"oauth": {}},
            user_sub="user-sub-1", task_scope="user", agent_name="dev-agent",
        )
        assert result is None

    def test_bearer_mcp_merges_both_injections(self, patch_resolver):
        patch_resolver.set_manifest(_build_mcp_env_manifest(
            ["VENDOR_TOKEN"], bearer_required=True, env_injection=["CLI_TOKEN"],
        ))
        _write_token_file(patch_resolver.token_dir, "primary", "tok_xyz")

        result = credential_resolver._resolve_oauth_mcp(
            mcp_name="some-mcp", cred_type_info={"oauth": {}},
            user_sub="user-sub-1", task_scope="user", agent_name="dev-agent",
        )
        # The MCP's own token env is delivered; the shell's names are not.
        assert result == {"VENDOR_TOKEN": "tok_xyz"}


class TestResolverTokenCredential:
    """The token by reference beside its value: read fresh at every fetch."""

    def _resolve(self, patch_resolver, expires_at):
        patch_resolver.set_manifest(_build_mcp_env_manifest(["VENDOR_TOKEN"]))
        path = _write_token_file(patch_resolver.token_dir, "primary", "tok_1")
        raw = json.loads(path.read_text())
        raw.update(expires_at=expires_at, refresh_token="the-refresh-token", scopes=["a", "b"])
        path.write_text(json.dumps(raw))
        creds: dict = {}
        out = credential_resolver._resolve_oauth_mcp(
            mcp_name="notion-mcp", cred_type_info={"oauth": {}},
            user_sub="user-sub-1", task_scope="user", agent_name="dev-agent",
            token_credentials=creds,
        )
        return out, creds["notion-mcp"]

    def test_a_token_that_expires_within_a_session_renews(self, patch_resolver):
        from datetime import datetime, timedelta, timezone
        soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        out, cred = self._resolve(patch_resolver, soon)
        assert cred.renews is True and cred.env_names == ("VENDOR_TOKEN",)
        assert cred.token_ref.account_label == "primary"
        assert out["VENDOR_TOKEN"] == "tok_1"
        assert out["OTO_TOKEN_EXPIRES_AT"] == soon and out["OTO_TOKEN_SCOPES"] == "a b"
        assert out["OTO_TOKEN_ACCOUNT"] == "primary"
        assert "the-refresh-token" not in json.dumps(out)

    def test_a_token_far_from_its_expiry_does_not_renew(self, patch_resolver):
        assert self._resolve(patch_resolver, "2099-01-01T00:00:00Z")[1].renews is False

    def test_a_manifest_still_naming_the_token_folder_says_to_install_its_new_package(self, patch_resolver):
        manifest = _build_mcp_env_manifest(None)
        manifest.legacy_token_dir = True
        patch_resolver.set_manifest(manifest)
        _write_token_file(patch_resolver.token_dir, "primary", "tok")
        with pytest.raises(credential_resolver.CredentialUnavailable, match="new package"):
            credential_resolver._resolve_oauth_mcp(
                mcp_name="old-mcp", cred_type_info={"oauth": {}},
                user_sub="user-sub-1", task_scope="user", agent_name="dev-agent",
            )


class TestCallerSecretClassification:
    def test_mcp_env_names_classified_as_pure_secrets(
        self, patch_resolver, monkeypatch,
    ):
        """resolve_credentials puts mcp_env_injection names into secret_keys
        (broker-bundle-only, stripped from config files) and keeps them OUT
        of bash_env_keys; an env_injection name reaches no environment."""
        manifest = _build_mcp_env_manifest(
            ["NOTION_TOKEN"], env_injection=["CLI_TOKEN"],
        )
        patch_resolver.set_manifest(manifest)
        _write_token_file(patch_resolver.token_dir, "primary", "ntn_secret_2")
        monkeypatch.setattr(
            "services.mcp.mcp_registry.get_agent_mcps_all_placements",
            lambda agent: [manifest],
        )
        # Real schema shape: `oauth` is a presence FLAG (bool), not the dict —
        # the regression that broke warmup on was assuming dict here.
        monkeypatch.setattr(
            "services.mcp.mcp_registry.get_credential_schema",
            lambda m: {"type": "per_user", "oauth": True, "label": "Notion"},
        )

        res = credential_resolver.resolve_credentials(
            "dev-agent", "user-sub-1", task_scope="user",
        )

        assert res.env_by_mcp["notion-mcp"]["NOTION_TOKEN"] == "ntn_secret_2"
        assert "NOTION_TOKEN" in res.secret_keys          # broker-only
        assert "NOTION_TOKEN" not in res.bash_env_keys    # never in bash env
        assert "CLI_TOKEN" not in res.env_vars and res.bash_env_keys == git_keys({})
        assert "notion-mcp" in res.available_mcps
        assert res.cli_credentials == {}                  # no git host named


# ═══════════════════════════════════════════════════════════════════════════
# One tool gives git and gh their credential, settings and reach
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def two_tools(monkeypatch, tmp_path):
    """Two GitHub tools on one agent, each on its own account and token: the
    first narrowed to one repository and read only, the second not."""
    from auth import github_reach
    tools = {}
    for name, label, token in (("gh-one", "acct-one", "tok-one"), ("gh-two", "acct-two", "tok-two")):
        manifest = _build_manifest(["GH_TOKEN"], git_credential_helper=_GH_HELPER)
        manifest.name = name
        tools[name] = (manifest, label)
        _write_token_file(tmp_path, label, token)
    reaches = {"gh-one": github_reach.reach_of(["acme/app"], True), "gh-two": None}
    withheld: dict[str, str] = {}
    monkeypatch.setattr("services.mcp.mcp_registry.get_manifest", lambda name: tools[name][0])
    monkeypatch.setattr("services.mcp.mcp_registry.get_agent_mcps_all_placements",
                        lambda agent: [tools["gh-one"][0], tools["gh-two"][0]])
    monkeypatch.setattr("services.mcp.mcp_registry.get_agent_mcps",
                        lambda agent, *, placement=None: [tools["gh-one"][0], tools["gh-two"][0]])
    monkeypatch.setattr("services.mcp.mcp_registry.get_credential_schema",
                        lambda m: {"type": "per_user", "oauth": True, "label": "GitHub"})
    monkeypatch.setattr("services.oauth.oauth_account_store.get_token_dir",
                        lambda username="", *, provider_id="": tmp_path)
    monkeypatch.setattr(credential_resolver, "pick_account",
                        lambda mcp, agent, *, user_sub="", only_owner=None: credential_resolver.AccountRef(
                            label=tools[mcp][1], owner_sub=user_sub or "owner-1"))
    monkeypatch.setattr(credential_resolver, "binding_reach", lambda mcp, agent, **kw: reaches[mcp])
    monkeypatch.setattr(credential_resolver, "personal_withheld_reason",
                        lambda manifest, *a, **kw: withheld.get(manifest.name, ""))
    monkeypatch.setattr("storage.database.get_username_by_sub", lambda sub: "alice")
    return SimpleNamespace(reaches=reaches, withheld=withheld, tools=tools)


def _git_settings(env: dict) -> dict[str, str]:
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}


class TestOneToolGivesGit:
    def test_one_tool_gives_git_its_credential_settings_and_reach(self, two_tools):
        """The first tool that delivers for a host gives git its settings, its
        credential and its reach together; a later tool writes nothing for git."""
        res = credential_resolver.resolve_credentials("dev-agent", "user-sub-1", task_scope="user")

        settings = _git_settings(res.env_vars)
        assert settings["credential.https://github.com.useHttpPath"] == "true"
        assert "url.https://github.com/otodock-read-only/.pushInsteadOf" in settings
        assert res.git_owner == {"github.com": "gh-one"}
        assert res.cli_credentials["gh-one"].reach == two_tools.reaches["gh-one"].to_dict()
        assert res.cli_credentials["gh-one"].token_ref.account_label == "acct-one"
        assert {"gh-one", "gh-two"} <= res.available_mcps

    def test_a_left_out_tool_keeps_the_first_tools_git_settings(self, two_tools):
        """A later tool left out of the session never writes git's plain
        settings over the first tool's."""
        two_tools.withheld["gh-two"] = "the account stays off this computer"

        res = credential_resolver.resolve_credentials(
            "dev-agent", None, task_scope="agent", only_owner="owner-1")

        settings = _git_settings(res.env_vars)
        assert "url.https://github.com/otodock-read-only/.pushInsteadOf" in settings
        assert settings["credential.https://github.com.useHttpPath"] == "true"
        assert res.git_owner == {"github.com": "gh-one"}
        assert "gh-two" in res.excluded_mcps

    def test_a_tool_that_delivers_nothing_claims_no_host(self, two_tools):
        """A first tool left out claims nothing: the next tool's settings and
        credential stand, as today's pick."""
        two_tools.withheld["gh-one"] = "the account stays off this computer"

        res = credential_resolver.resolve_credentials(
            "dev-agent", None, task_scope="agent", only_owner="owner-1")

        settings = _git_settings(res.env_vars)
        assert "credential.https://github.com.useHttpPath" not in settings
        assert settings["credential.https://github.com.helper"] == credential_resolver.PLATFORM_GIT_HELPER
        assert res.git_owner == {"github.com": "gh-two"}
        assert res.cli_credentials["gh-two"].token_ref.account_label == "acct-two"

    def test_a_tool_the_session_build_leaves_out_claims_nothing(self, two_tools, monkeypatch, tmp_path):
        """A first tool that delivers but that the session build leaves out
        (here by the session's kind) gives git nothing: the second tool's
        credential and settings stand in the session."""
        from services.mcp import mcp_registry
        from tests.mcp.test_mcp_broker_activation import _FakeManifest, _stub_assembly
        for name, (manifest, label) in list(two_tools.tools.items()):
            two_tools.tools[name] = (_FakeManifest(name, oauth=manifest.credentials.oauth), label)
        two_tools.tools["gh-one"][0].exclude_from = ["dashboard"]
        real = credential_resolver.resolve_credentials
        _stub_assembly(monkeypatch, [two_tools.tools[n][0] for n in ("gh-one", "gh-two")],
                       env_by_mcp={}, tmp_path=tmp_path)
        monkeypatch.setattr(credential_resolver, "resolve_credentials", real)

        _p, flat, excluded, bundles, _ = mcp_registry.build_session_mcp_config(
            "dev-agent", "user-sub-1", task_scope="user")

        assert "gh-one" in excluded and "gh-one" not in bundles
        assert bundles["gh-two"].cli.token_ref.account_label == "acct-two"
        settings = _git_settings(flat)
        assert "url.https://github.com/otodock-read-only/.pushInsteadOf" not in settings
        assert "credential.https://github.com.useHttpPath" not in settings
        assert settings["credential.https://github.com.helper"] == credential_resolver.PLATFORM_GIT_HELPER
        # Both kept: the first gives git its credential, the second none.
        two_tools.tools["gh-one"][0].exclude_from = []
        _p, flat, excluded, bundles, _ = mcp_registry.build_session_mcp_config(
            "dev-agent", "user-sub-1", task_scope="user")
        assert bundles["gh-one"].cli.token_ref.account_label == "acct-one" and bundles["gh-two"].cli is None
        assert "url.https://github.com/otodock-read-only/.pushInsteadOf" in _git_settings(flat)

    @pytest.mark.parametrize("scope", ["user", "agent"])
    def test_a_build_records_the_rows_it_read_before_a_change(self, two_tools, monkeypatch, tmp_path, scope):
        """A session build records when it read its account rows and which,
        in the scope it resolved: a change of one of them that lands while it
        builds leaves the session built before the change, and a chat's start
        on it is refused, and a later build of the same id leaves the session
        that runs on the old build; a change of another row does none of it."""
        import uuid

        from core.session import session_state
        from services.mcp import mcp_registry
        from tests.mcp.test_mcp_broker_activation import _FakeManifest, _stub_assembly
        for name, (manifest, label) in list(two_tools.tools.items()):
            two_tools.tools[name] = (_FakeManifest(name, oauth=manifest.credentials.oauth), label)
        real = credential_resolver.resolve_credentials
        _stub_assembly(monkeypatch, [two_tools.tools[n][0] for n in ("gh-one", "gh-two")],
                       env_by_mcp={}, tmp_path=tmp_path)
        personal = scope == "user"
        user = "user-sub-1" if personal else None
        changed: list[tuple] = []

        def changes_while_built(*a, **k):
            result = real(*a, **k)
            for row in changed:
                session_state.note_reach_changed(*row, personal=personal)
            return result
        monkeypatch.setattr(credential_resolver, "resolve_credentials", changes_while_built)
        owner = "user-sub-1" if personal else "owner-1"
        built, other = str(uuid.uuid4()), str(uuid.uuid4())
        try:
            changed[:] = [("dev-agent", "gh-one", owner, "acct-one")]
            mcp_registry.build_session_mcp_config("dev-agent", user, task_scope=scope, session_id=built)
            assert session_state.built_before_change(built)
            with pytest.raises(session_state.StaleBuild):
                session_state.refuse_stale(built, "dashboard")
            # Registered, then built again under its id with nothing changing (a
            # continued round's own build): the session that runs is the old build's.
            from auth.path_policy import SecurityContext
            from core import placement
            session_state.set_session_security(built, SecurityContext(
                role="editor", username="", agent="dev-agent", is_admin_agent=False,
                placement=placement.LOCAL_PLACEMENT))
            changed.clear()
            mcp_registry.build_session_mcp_config("dev-agent", user, task_scope=scope, session_id=built)
            assert not session_state.built_before_change(built)
            assert session_state.runs_built_before_change(built)
            changed[:] = [("dev-agent", "gh-one", owner, "another")]
            mcp_registry.build_session_mcp_config("dev-agent", user, task_scope=scope, session_id=other)
            assert not session_state.built_before_change(other)
            session_state.refuse_stale(other, "dashboard")
        finally:
            for sid in (built, other):
                session_state.cleanup_session_permission_state(sid)

    def test_a_team_switch_while_a_build_reads_refuses_the_chats_start(self, two_tools, monkeypatch, tmp_path):
        """A build's read time comes before it reads whose accounts it uses,
        or is its caller's, taken before the caller's own reads: a switch of
        the agent's team account after it refuses a chat's start on the
        build with ``STALE_START``, and a build that read after it starts."""
        import time
        import uuid

        from core.session import session_state
        from services.mcp import account_context, mcp_registry
        from tests.mcp.test_mcp_broker_activation import _FakeManifest, _stub_assembly
        for name, (manifest, label) in list(two_tools.tools.items()):
            two_tools.tools[name] = (_FakeManifest(name, oauth=manifest.credentials.oauth), label)
        _stub_assembly(monkeypatch, [two_tools.tools[n][0] for n in ("gh-one", "gh-two")],
                       env_by_mcp={}, tmp_path=tmp_path)
        real = account_context.credential_identity

        def switched_while_read(*a, **k):
            session_state.note_setup_changed("dev-agent")
            return real(*a, **k)
        raced, after, called = (str(uuid.uuid4()) for _ in range(3))
        try:
            monkeypatch.setattr(account_context, "credential_identity", switched_while_read)
            mcp_registry.build_session_mcp_config("dev-agent", "user-sub-1", session_id=raced)
            with pytest.raises(session_state.StaleBuild) as refused:
                session_state.refuse_stale(raced, "dashboard")
            assert str(refused.value) == session_state.STALE_START
            monkeypatch.setattr(account_context, "credential_identity", real)
            mcp_registry.build_session_mcp_config("dev-agent", "user-sub-1", session_id=after)
            session_state.refuse_stale(after, "dashboard")
            # A caller that read before the switch hands its own time in.
            before = time.monotonic()
            session_state.note_setup_changed("dev-agent")
            mcp_registry.build_session_mcp_config("dev-agent", "user-sub-1", session_id=called, read_at=before)
            assert session_state.built_before_change(called)
        finally:
            session_state._setup_changes.pop("dev-agent", None)
            for sid in (raced, after, called):
                session_state.cleanup_session_permission_state(sid)

    def test_a_step_takes_the_first_tools_credential(self, two_tools):
        """An app step takes the same tool's token as the session's git: the
        first that gives one."""
        two_tools.reaches["gh-one"] = None

        env = credential_resolver.cli_token_env(
            "dev-agent", "user-sub-1", task_scope="user", providers=["github"])

        assert env["GH_TOKEN"] == "tok-one"

    def test_a_step_gets_nothing_a_listed_first_tool_withholds(self, two_tools, monkeypatch):
        """A first tool whose list a user token cannot carry gives a step
        nothing, and a later tool never gives it a wider token instead."""
        monkeypatch.setattr("storage.identity.credential_store.get_service_agent_binding",
                            lambda mcp, agent, **kw: None)

        env = credential_resolver.cli_token_env(
            "dev-agent", "user-sub-1", task_scope="user", providers=["github"])

        assert "GH_TOKEN" not in env

    def test_two_hosts_keep_each_hosts_git_settings(self, two_tools):
        """git's settings are one numbered list: a tool of a second host adds
        its entries beside the first host's, Read only's push rule kept."""
        other = _build_manifest(["GL_TOKEN"], git_credential_helper={"host": "git.example.com", "helper": "x"})
        other.name = "gh-two"
        two_tools.tools["gh-two"] = (other, "acct-two")

        res = credential_resolver.resolve_credentials("dev-agent", "user-sub-1", task_scope="user")

        settings = _git_settings(res.env_vars)
        assert "url.https://github.com/otodock-read-only/.pushInsteadOf" in settings
        assert settings["credential.https://github.com.useHttpPath"] == "true"
        assert settings["credential.https://git.example.com.helper"] == credential_resolver.PLATFORM_GIT_HELPER
        assert res.git_owner == {"github.com": "gh-one", "git.example.com": "gh-two"}
