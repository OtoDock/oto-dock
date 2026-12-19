"""The engine descriptor's contract.

Registration-time invariants every registered layer must satisfy, so a
fourth engine that declares itself wrong fails CI instead of the field:
the declared default model is one the layer serves; the three flags that
shadow ABC default methods agree with the methods; the pin keys are the
frozen satellite vocabulary; ``to_dict()`` carries the four groups.
"""

import sys

from tests._paths import PROXY_DIR as _PROXY_DIR

if str(_PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(_PROXY_DIR))

from core.events import tool_roles
from core.execution_layer import (
    AUTH_TYPES,
    IN_BAND_KINDS,
    PERMISSION_MODES,
    PROVIDER_KINDS,
    WINDOW_ROLES,
    WINDOW_SCOPES,
    ExecutionLayer,
    LayerCapabilities,
)
from core.remote_engine_adapter import RemoteEngineAdapter
from core.session.session_manager import account_label_for, get_all_layers

# The satellite reads the pinned CLI versions under exactly these keys
# (satellite/host/cli_versions.py _PIN_KEYS, fail-open on anything else).
_FROZEN_PIN_KEYS = {"claude_code", "codex"}


def test_declared_default_model_is_one_the_layer_serves():
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        served = {m["value"] for m in caps.models if m.get("value")}
        assert caps.model_policy.default_model in served, (
            f"{path} declares default_model={caps.model_policy.default_model!r} "
            f"but its models are {sorted(served)}"
        )


def test_method_shadowing_flags_agree_with_the_methods():
    # supports_steer / supports_compact / supports_interrupt_for_queued exist
    # as DATA because shared code must know without calling the method; this
    # binds each flag to the override so they cannot drift. The method is the
    # layer's own for an engine that holds its sessions in the proxy, and its
    # remote adapter's for an engine whose sessions run on a machine. An
    # adapter has no stop-and-send of its own: the remote layer reads the
    # flag and sends the adapter's soft interrupt frame
    # (``remote_abort.interrupt_for_queued``).
    # Scoped to the registry: the remote layer (not registered — a placement,
    # not an engine) overrides all three as forwarders.
    for path, layer in get_all_layers().items():
        b = layer.capabilities.behaviour
        if isinstance(layer, ExecutionLayer):
            cls, base = type(layer), ExecutionLayer
            assert b.supports_interrupt_for_queued == (
                cls.interrupt_for_queued is not ExecutionLayer.interrupt_for_queued
            ), path
        else:
            cls, base = type(layer.remote_adapter()), RemoteEngineAdapter
        assert b.supports_steer == (cls.steer is not base.steer), path
        assert b.supports_compact == (cls.compact is not base.compact), path


def test_pin_keys_are_the_frozen_satellite_vocabulary():
    for path, layer in get_all_layers().items():
        rt = layer.capabilities.runtime
        if rt.binary:
            assert rt.pin_key in _FROZEN_PIN_KEYS, (path, rt.pin_key)
            assert layer.pinned_cli_version(), path
        else:
            assert rt.pin_key == "" and layer.pinned_cli_version() == "", path


def test_to_dict_carries_the_groups_and_keeps_the_flat_contract():
    for layer in get_all_layers().values():
        d = layer.capabilities.to_dict()
        # The nineteen flat fields are the public contract — still there.
        for key in ("name", "display_name", "supports_plan_mode", "models",
                    "effort_levels", "mcp_config_format", "providers"):
            assert key in d
        for group in ("identity", "runtime", "behaviour", "model_policy", "auth", "usage"):
            assert isinstance(d[group], dict), group
        assert d["identity"]["short_name"] == layer.engine_name
        assert d["auth"]["auth_types"] == list(layer.capabilities.auth.auth_types)
        assert [w["key"] for w in d["usage"]["windows"]] == [
            s.key for s in layer.capabilities.usage.windows]


def test_descriptor_built_with_flat_fields_alone_still_constructs():
    # The remote layer's synthetic descriptor passes only the flat fields;
    # every group must default.
    caps = LayerCapabilities(name="remote", display_name="Remote Execution")
    assert caps.runtime.has_os_process is False
    assert caps.model_policy.default_model == ""
    assert caps.to_dict()["behaviour"]["supports_steer"] is False


def test_engine_name_is_the_declared_short_name():
    names = {l.engine_name for l in get_all_layers().values()}
    assert names == {"claude", "codex", "direct"}


# --- auth --------------------------------------------------------------------

def test_auth_types_are_the_storage_vocabulary():
    # ``execution_layer_subscriptions.auth_type`` takes exactly these values;
    # an engine declares the subset its rows may carry, and declares SOME.
    for path, layer in get_all_layers().items():
        declared = layer.capabilities.auth.auth_types
        assert declared, path
        assert set(declared) <= set(AUTH_TYPES), (path, declared)
        assert len(set(declared)) == len(declared), (path, declared)


def test_an_engine_with_a_login_names_its_vendor_and_account():
    # The OAuth routes bind to an engine by its vendor, and every message
    # about an OAuth account names the product ("Claude", "ChatGPT").
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        if "oauth" in caps.auth.auth_types:
            assert caps.identity.vendor_id, path
            assert caps.identity.account_label, path


# The two login SHAPES the dashboard renders: a popup whose page shows a
# code the user pastes back, or a verification URL plus a one-time code the
# page polls on. The value names the UI, not the grant; the vendor routes
# stay bound by vendor_id.
_OAUTH_FLOWS = {"code_paste", "device_code"}


def test_oauth_flow_is_declared_exactly_when_the_engine_has_a_login():
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        if "oauth" in caps.auth.auth_types:
            assert caps.auth.oauth_flow in _OAUTH_FLOWS, (path, caps.auth.oauth_flow)
        else:
            assert caps.auth.oauth_flow == "", (path, caps.auth.oauth_flow)
        assert caps.to_dict()["auth"]["oauth_flow"] == caps.auth.oauth_flow


# --- the credential file ----------------------------------------------------

# The two rows a released satellite clamps on
# (satellite/sessions/session_manager.py credentials_update: kind ∈ {claude,
# codex}, dir suffix and filename derived from kind). A fourth engine with a
# credential file fails HERE by design until the satellite learns its row.
# The start-payload key that carries the file is the engine's own wire
# vocabulary (its remote adapter writes it, its satellite session classes
# read it) — pinned by the remote-adapter contract test, not here.
_FROZEN_CREDENTIAL_FILES = {
    ("claude", ".claude", ".credentials.json"),
    ("codex", ".codex", "auth.json"),
}


def test_credential_file_is_one_of_the_frozen_rows_or_none():
    for path, layer in get_all_layers().items():
        spec = layer.capabilities.auth.credential_file
        if spec is None:
            continue
        row = (spec.wire_kind, spec.dirname, spec.filename)
        assert row in _FROZEN_CREDENTIAL_FILES, (path, row)


def test_config_dir_agrees_with_the_credential_dir_where_both_exist():
    # Two facts that coincide for both CLI engines — the sandbox config dir
    # is a runtime fact, the credential dir is the satellite clamp's — and
    # neither reads the other; a fourth engine that splits them fails here.
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        spec = caps.auth.credential_file
        if spec is not None and caps.runtime.config_dir_name:
            assert caps.runtime.config_dir_name == spec.dirname, path


def test_remote_runtime_facts_follow_supports_remote_execution():
    # An engine that runs on a satellite has a proxy-side event queue to
    # size; one that never does declares none. A self-waking engine has a
    # process to wake.
    for path, layer in get_all_layers().items():
        rt = layer.capabilities.runtime
        assert (rt.event_queue_depth > 0) == rt.supports_remote_execution, path
        if rt.self_wakes:
            assert rt.has_os_process, path
        if rt.interactive_submit_backstop:
            assert rt.supports_interactive_pty, path
        if rt.interactive_reports_model:
            assert rt.supports_interactive_pty, path


# A pick inside each engine's terminal, as its stream records it.
_PICKS = {
    "claude-code-cli": [
        '{"type": "user", "uuid": "u1", "message": {"role": "user", "content": '
        '"<command-name>/model</command-name><command-args>claude-opus-5-5</command-args>"}}',
        '{"type": "user", "uuid": "u2", "message": {"role": "user", "content": "go on"}}',
        '{"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "id": "m1", '
        '"model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}]}}',
    ],
    "codex-cli": [
        '{"type": "turn_context", "payload": {"turn_id": "a", "model": "gpt-6.1-sol", '
        '"collaboration_mode": {"mode": "default"}}}',
        '{"type": "turn_context", "payload": {"turn_id": "b", "model": "gpt-6-astra", '
        '"collaboration_mode": {"mode": "default"}}}',
    ],
}


def test_an_engine_that_reports_a_terminal_pick_names_one_from_its_stream(monkeypatch):
    # The capability is the contract the terminal's pump reads: an engine
    # declares it exactly when its own tailer names a person's pick, so the
    # pump never asks which engine runs.
    from storage import database as task_store
    monkeypatch.setattr(task_store, "add_chat_message", lambda *a, **k: 1, raising=False)
    monkeypatch.setattr(task_store, "rebuild_chat_search", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(task_store, "get_chat", lambda *a, **k: {"title": "t"}, raising=False)
    declared = {path for path, layer in get_all_layers().items()
                if layer.capabilities.runtime.interactive_reports_model}
    assert declared == set(_PICKS)
    for path in declared:
        tailer = get_all_layers()[path].transcript_tailer()
        tailer.forget("contract-pick")
        got = tailer.tail_lines("contract-pick", "contract-chat", _PICKS[path])
        tailer.forget("contract-pick")
        assert got.get("model_chosen"), path


def test_the_remote_adapter_matches_supports_remote_execution():
    # An engine that runs on a satellite has a RemoteEngineAdapter (its
    # satellite-protocol half); one that never does has none. The adapter's
    # private env keys are engine-PRIVATE names (no two engines share one),
    # and its soft-interrupt frame is a satellite frame name.
    from core.execution_layer import RemoteEngineAdapter
    seen_private: dict[str, str] = {}
    for path, layer in get_all_layers().items():
        adapter = layer.remote_adapter()
        assert (adapter is not None) == layer.capabilities.runtime.supports_remote_execution, path
        if adapter is None:
            continue
        assert isinstance(adapter, RemoteEngineAdapter), path
        assert layer.remote_adapter() is adapter, path          # one per layer
        assert adapter.soft_interrupt_frame(), path
        for key in adapter.private_env_keys:
            assert key not in seen_private, (path, key, seen_private[key])
            seen_private[key] = path


def test_the_interactive_transcript_tailer_matches_the_declaration():
    # An engine with a TUI persists that TUI's transcript; one without has
    # no tailer to hand the interactive session.
    for path, layer in get_all_layers().items():
        has_tui = layer.capabilities.runtime.supports_interactive_pty
        tailer = layer.transcript_tailer()
        assert (tailer is not None) == has_tui, path
        if tailer is not None:
            assert callable(getattr(tailer, "resolve_and_tail", None)), path
            assert callable(getattr(tailer, "forget", None)), path


def test_the_credential_adapter_matches_the_declaration():
    # Every registered engine maps a subscription to its env (the default
    # RAISES, so an engine that forgets cannot spawn with no credentials);
    # an engine that declares a credential file produces and consumes it,
    # one that declares none does neither.
    for path, layer in get_all_layers().items():
        cls = type(layer)
        assert cls.subscription_env is not ExecutionLayer.subscription_env, path
        has_file = layer.capabilities.auth.credential_file is not None
        assert has_file == (
            cls.credential_file_payload is not ExecutionLayer.credential_file_payload), path
        assert has_file == (
            cls.credential_file_from_env is not ExecutionLayer.credential_file_from_env), path


# --- usage -------------------------------------------------------------------

def test_declared_windows_have_distinct_keys_and_a_quota_window():
    # The drain order reads the account's quota windows (the soonest reset
    # with room, quota_reset), the day cap and the alerts the first one; a
    # model's window is one per family and at most one is declared.
    for path, layer in get_all_layers().items():
        specs = layer.capabilities.usage.windows
        keys = [s.key for s in specs]
        assert len(set(keys)) == len(keys), (path, keys)
        for s in specs:
            assert s.role in WINDOW_ROLES, (path, s)
            assert s.scope in WINDOW_SCOPES, (path, s)
            assert s.length_s > 0 and s.label, (path, s)
        if specs:
            assert any(s.role == "quota" and s.scope == "account" for s in specs), (path, specs)
            assert [s.scope for s in specs].count("model") <= 1, (path, specs)


def test_in_band_reports_are_declared_once_per_kind():
    # Where a live session reports its account's windows, and whether the
    # platform may act on it (a reading) or only show it (a hint).
    for path, layer in get_all_layers().items():
        in_band = layer.capabilities.usage.in_band
        assert len({b.kind for b in in_band}) == len(in_band), path
        assert len({b.source for b in in_band}) == len(in_band), path
        for b in in_band:
            assert b.kind in IN_BAND_KINDS and b.source and b.source != "poll", (path, b)
            if b.kind == "terminal":
                assert not b.trusted, (path, b)
        if in_band:
            assert layer.capabilities.usage.windows, path


def test_an_engine_without_a_login_declares_no_windows():
    # A vendor reports usage windows on a LOGIN; keys are metered, not capped.
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        if "oauth" not in caps.auth.auth_types:
            assert caps.usage.windows == (), path


def test_the_login_and_usage_adapters_match_the_declarations():
    # An engine that takes a login refreshes it; an engine that declares
    # windows asks its vendor for them, parses them, and records its
    # in-band events — and one that declares neither overrides none of it.
    for path, layer in get_all_layers().items():
        cls = type(layer)
        caps = layer.capabilities
        has_login = "oauth" in caps.auth.auth_types
        assert has_login == (cls.refresh_oauth is not ExecutionLayer.refresh_oauth), path
        has_windows = bool(caps.usage.windows)
        for name in ("usage_request", "parse_usage", "record_usage_event"):
            assert has_windows == (getattr(cls, name) is not getattr(ExecutionLayer, name)), (path, name)


def test_account_label_is_tolerant_of_an_unknown_engine():
    assert account_label_for("claude-code-cli") == "Claude"
    assert account_label_for("codex-cli") == "ChatGPT"
    assert account_label_for("direct-llm", "AI engine") == "AI engine"   # no account product
    assert account_label_for("acme-cli", "AI engine") == "AI engine"     # never raises


# ---------------------------------------------------------------------------
# Effort per provider: every providers[] entry says which platform levels its
# API takes and which of them a model row's flag gates, so the dashboard's
# effort ladder and the admin xhigh checkbox read a declaration instead of a
# provider name.
# ---------------------------------------------------------------------------

_PROVIDER_KEYS = {"id", "label", "requires_key", "effort_scale", "effort_per_model",
                  "kind", "relay_path", "api_path"}


def _sub_sequence(part: list[str], whole: list[str]) -> bool:
    it = iter(whole)
    return all(any(w == p for w in it) for p in part)


def test_every_provider_entry_declares_its_effort_ladder():
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        assert caps.providers, f"{path} declares no providers (at least its vendor)"
        for entry in caps.providers:
            assert set(entry) == _PROVIDER_KEYS, (path, entry)
            scale, per_model = entry["effort_scale"], entry["effort_per_model"]
            assert scale, (path, entry["id"])
            assert _sub_sequence(scale, caps.effort_levels), (path, entry["id"], scale)
            assert set(per_model) <= set(scale), (path, entry["id"], per_model)


def test_every_served_model_names_a_declared_provider():
    # The pool filters rows by the model's provider on a multi-provider
    # engine, and the admin card groups rows by it: a served row must resolve
    # to a provider the engine declares (this is what makes Claude declare
    # Anthropic).
    import config as app_config
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        declared = {p["id"] for p in caps.providers}
        for m in caps.models:
            if not m.get("value"):
                continue
            assert m.get("provider") in declared, (path, m["value"], m.get("provider"))
            assert app_config.get_model_provider(m["value"], layer=path) in declared, (path, m["value"])


def _entries(path: str) -> dict[str, dict]:
    return {p["id"]: p for p in get_all_layers()[path].capabilities.providers}


def test_the_effort_scales_agree_with_the_adapters():
    # Each declared scale is what the engine's effort map sends unchanged on
    # a model that takes it all — computed from the map where one exists.
    from core.layers.codex.helpers import map_effort_to_codex
    from core.layers.providers.openai_adapter import _EFFORT_TO_OPENAI

    codex = get_all_layers()["codex-cli"].capabilities
    assert "minimal" not in codex.effort_levels   # declared once, never mapped or offered
    codex_entries = _entries("codex-cli")
    assert codex_entries["openai"]["effort_scale"] == [
        lvl for lvl in codex.effort_levels if map_effort_to_codex(lvl, "gpt-6-astra") == lvl]
    for pid in ("ollama", "openai_compatible"):
        if pid in codex_entries:
            assert codex_entries[pid]["effort_scale"] == [
                lvl for lvl in codex.effort_levels if map_effort_to_codex(lvl, "qwen3:latest") == lvl]

    direct = get_all_layers()["direct-llm"].capabilities
    direct_entries = _entries("direct-llm")
    openai_scale = [lvl for lvl in direct.effort_levels if _EFFORT_TO_OPENAI.get(lvl) == lvl]
    for pid in ("openai", "ollama", "openai_compatible"):
        if pid in direct_entries:
            assert direct_entries[pid]["effort_scale"] == openai_scale, pid
    # Groq's API documents low / medium / high (gpt-oss); the adapter folds
    # the inherited OpenAI map onto that declaration, so xhigh, max and
    # ultra go out as high.
    groq_scale = direct_entries["groq"]["effort_scale"]
    assert groq_scale == openai_scale[:len(groq_scale)] and len(groq_scale) < len(openai_scale)
    from core.layers.providers.registry import get_adapter
    groq = get_adapter("groq")
    assert [groq._wire_effort(lvl) for lvl in direct.effort_levels] == [
        "low", "medium", "high", "high", "high"]
    assert get_adapter("openai")._wire_effort("max") == "xhigh"
    # Anthropic's rewrite is inline (anthropic_adapter.stream_response,
    # cli/spawn._build_persistent_cmd): every level but ultra goes through
    # as itself, xhigh only when the row supports it.
    for path in ("direct-llm", "claude-code-cli"):
        anthropic = _entries(path)["anthropic"]
        assert anthropic["effort_scale"] == ["low", "medium", "high", "xhigh", "max"], path
        assert anthropic["effort_per_model"] == ["xhigh"], path


def test_effort_per_model_names_a_flag_the_rows_carry():
    # xhigh is gated by supports_xhigh (read by cli/session.py, cli/remote.py
    # and anthropic_adapter.py); ultra by supports_ultra, which
    # get_layer_models emits only on an engine that offers it. Any other
    # per-model level would have no row flag to read.
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        for entry in caps.providers:
            for lvl in entry["effort_per_model"]:
                assert lvl in ("xhigh", "ultra"), (path, entry["id"], lvl)
                if lvl == "ultra":
                    assert any(m.get("supports_ultra") for m in caps.models), path


# ---------------------------------------------------------------------------
# The config dir, the interactive resume, the binary and the pin: the last
# three places shared code branched on an engine id became layer methods;
# each is bound to the declaration below.
# ---------------------------------------------------------------------------

def test_the_config_dir_builder_matches_the_declaration(monkeypatch):
    # Every registered engine prepares the config dir a session mounts
    # (the default raises); an engine with a config_dir_name returns
    # a dir of that name, one without still returns SOME dir (Direct LLM
    # keeps its plans and MCP config home in the .claude tree).
    monkeypatch.setattr("core.sandbox.skills_materializer.materialize_skills_for_sandbox",
                        lambda *a, **k: None)
    for path, layer in get_all_layers().items():
        cls = type(layer)
        assert cls.prepare_config_dir is not ExecutionLayer.prepare_config_dir, path
        d = layer.prepare_config_dir("scratch-agent", username="", scope="agent")
        assert d.is_dir(), (path, d)
        want = layer.capabilities.runtime.config_dir_name
        if want:
            assert d.name == want, (path, d.name, want)
        else:
            assert d.name.startswith("."), (path, d.name)


def test_the_pin_follows_the_binary():
    # pinned_cli_version() names a version exactly when the descriptor
    # declares a binary (the frozen-pin-key test above already binds the
    # version to the pin key).
    for path, layer in get_all_layers().items():
        has_binary = bool(layer.capabilities.runtime.binary)
        assert bool(layer.pinned_cli_version()) == has_binary, path


def test_the_pin_key_names_the_versions_md_row():
    # The env name the bootstrap headers export and the row VERSIONS.md
    # carries are the pin key upper-cased plus _VERSION — CLAUDE_CODE_VERSION
    # / CODEX_VERSION — so a fourth engine's pin reaches the installers with
    # no edit to the headers.
    import config as app_config
    for path, layer in get_all_layers().items():
        pin_key = layer.capabilities.runtime.pin_key
        if not pin_key:
            continue
        row = app_config._read_pinned_version(f"{pin_key.upper()}_VERSION")
        assert row and row == layer.pinned_cli_version(), (path, pin_key, row)


def test_the_installer_defaults_mirror_the_pins():
    # The Docker image installs the CLIs from the installer's own defaults
    # (proxy/Dockerfile runs scripts/install-baseline-tools.sh before
    # VERSIONS.md is copied in), so every image's CLI version is the
    # default baked into the script, not the VERSIONS.md row. Both scripts'
    # defaults must equal the row of each engine's pin key, or an image
    # ships one CLI version while the proxy and the satellites pin another.
    import re

    from tests._paths import REPO_ROOT
    sh = (REPO_ROOT / "scripts" / "install-baseline-tools.sh").read_text(encoding="utf-8")
    ps1 = (REPO_ROOT / "scripts" / "install-baseline-tools.ps1").read_text(encoding="utf-8")
    ps1_names = {"claude_code": "ClaudeCodeVersion", "codex": "CodexVersion"}
    for path, layer in get_all_layers().items():
        pin_key = layer.capabilities.runtime.pin_key
        if not pin_key:
            continue
        key = f"{pin_key.upper()}_VERSION"
        want = layer.pinned_cli_version()
        assert want, (path, key)
        sh_hits = re.findall(rf'^{key}="\$\{{{key}:-([^}}]+)\}}"$', sh, re.MULTILINE)
        assert sh_hits == [want], (path, key, sh_hits, want)
        var = ps1_names[pin_key]
        ps1_hits = re.findall(
            rf"^\s*\${var}\s*=\s*if \(\$env:{key}\) \{{ \$env:{key} \}} else \{{ '([^']+)' \}}$",
            ps1, re.MULTILINE,
        )
        assert ps1_hits == [want], (path, key, ps1_hits, want)


def test_the_installer_toolchain_defaults_mirror_the_pins():
    # The Docker image runs scripts/install-baseline-tools.sh before
    # VERSIONS.md is copied in, so uv, pnpm, Bun and sympy in every image are
    # the script's own defaults, as on any host run without the env
    # overrides. Only the Node default's major is used (the NodeSource line);
    # the whole value is held equal so "keep in sync" stays true.
    import re

    import config as app_config
    from tests._paths import REPO_ROOT
    sh = (REPO_ROOT / "scripts" / "install-baseline-tools.sh").read_text(encoding="utf-8")
    ps1 = (REPO_ROOT / "scripts" / "install-baseline-tools.ps1").read_text(encoding="utf-8")
    sh_vars = {"UV_VERSION": "uv_ver", "PNPM_VERSION": "pnpm_ver", "BUN_VERSION": "bun_ver",
               "SYMPY_VERSION": "sympy_ver", "NODE_VERSION": "node_ver",
               "PASST_VERSION": "passt_ver", "PASST_MIN_VERSION": "passt_min"}
    for key, var in sh_vars.items():
        want = app_config._read_pinned_version(key)
        assert want, key
        hits = re.findall(rf'^\s*local {var}="\$\{{{key}:-([^}}]+)\}}"', sh, re.MULTILINE)
        assert hits == [want], (key, hits, want)
    # The image builds the pinned passt from its tag and refuses any other
    # commit: the commit the installer carries is the tag's own.
    commits = re.findall(r'^\s*local passt_commit="([0-9a-f]{40})"$', sh, re.MULTILINE)
    short = app_config._read_pinned_version("PASST_VERSION").rsplit(".", 1)[1]
    assert len(commits) == 1 and commits[0].startswith(short), (commits, short)
    assert commits[0] in (REPO_ROOT / "VERSIONS.md").read_text(encoding="utf-8")
    for key, var in {"UV_VERSION": "UvVersion", "PNPM_VERSION": "PnpmVersion"}.items():
        want = app_config._read_pinned_version(key)
        hits = re.findall(
            rf"^\s*\${var}\s*=\s*if \(\$env:{key}\) \{{ \$env:{key} \}} else \{{ '([^']+)' \}}$",
            ps1, re.MULTILINE)
        assert hits == [want], (key, hits, want)
    sympy = app_config._read_pinned_version("SYMPY_VERSION")
    assert re.findall(r"sympy==([0-9][0-9.]*)", ps1) == [sympy]
    # pnpm 12 puts its native binary in place in its own install step, which
    # npm 12 skips unless the package is allowed: every pnpm install line
    # allows it (the .sh installs and upgrades, the .ps1 has one line).
    sh_pnpm = re.findall(r"npm install -g[^\n]*pnpm@\$\{pnpm_ver\}", sh)
    ps1_pnpm = re.findall(r"npm install -g[^\n]*pnpm@\$PnpmVersion", ps1)
    assert len(sh_pnpm) == 2 and len(ps1_pnpm) == 1, (sh_pnpm, ps1_pnpm)
    assert all("--allow-scripts=pnpm " in line for line in sh_pnpm + ps1_pnpm), (sh_pnpm, ps1_pnpm)


def test_the_download_hashes_mirror_their_rows():
    # A download the installers run or install is checked against a row
    # "<version>:<sha256>" (VERSIONS.md "Checked downloads"); the scripts
    # carry each row as a default, as the image's build reads them before
    # VERSIONS.md is in. A version that moved without its hashes fails here.
    import re

    import config as app_config
    from tests._paths import REPO_ROOT
    sh = (REPO_ROOT / "scripts" / "install-baseline-tools.sh").read_text(encoding="utf-8")
    ps1 = (REPO_ROOT / "scripts" / "install-baseline-tools.ps1").read_text(encoding="utf-8")
    rows = {"BUN_SHA256_LINUX_X64": ("BUN_VERSION", sh), "BUN_SHA256_LINUX_X64_BASELINE": ("BUN_VERSION", sh),
            "BUN_SHA256_LINUX_AARCH64": ("BUN_VERSION", sh), "UV_SHA256_WINDOWS_X86_64": ("UV_VERSION", ps1),
            "UV_SHA256_WINDOWS_AARCH64": ("UV_VERSION", ps1),
            "HOMEBREW_INSTALL_SHA256": ("HOMEBREW_INSTALL_COMMIT", sh)}
    for key, (version_key, script) in rows.items():
        row = app_config._read_pinned_version(key)
        version, _, sha = row.partition(":")
        assert version == app_config._read_pinned_version(version_key) and re.fullmatch(r"[0-9a-f]{64}", sha), key
        defaults = re.findall(rf"\b{key}:-([^}}]+)\}}", script) + re.findall(
            rf"if \(\$env:{key}\) \{{ \$env:{key} \}} else \{{ '([^']+)' \}}", script)
        assert defaults == [row], (key, defaults, row)
    commit = app_config._read_pinned_version("HOMEBREW_INSTALL_COMMIT")
    assert re.findall(r'^HOMEBREW_INSTALL_COMMIT="\$\{HOMEBREW_INSTALL_COMMIT:-([0-9a-f]{40})\}"$', sh, re.M) == [commit]
    pipx = app_config._read_pinned_version("PIPX_VERSION")
    assert re.findall(r"^\$PipxVersion = if \(\$env:PIPX_VERSION\) \{ \$env:PIPX_VERSION \} else \{ '([^']+)' \}$",
                      ps1, re.M) == [pipx]


def test_the_image_defaults_mirror_the_pins():
    # A bare `docker build` or `docker compose up` (no scripts/versions.sh in
    # front) takes the Dockerfile ARG and compose literal defaults, and T1
    # builds the file-tools sidecar that way, so each default equals its
    # VERSIONS.md row; so do CI's Postgres service images and dev-setup's
    # fallbacks. A workflow missing from this checkout is not read.
    import re

    import config as app_config
    from tests._paths import REPO_ROOT
    python_image = app_config._read_pinned_version("PYTHON_IMAGE")
    node_image = app_config._read_pinned_version("NODE_IMAGE")
    postgres_image = app_config._read_pinned_version("POSTGRES_IMAGE")
    assert python_image and node_image and postgres_image
    for rel in ("proxy/Dockerfile", "phone/Dockerfile", "mcps/custom/file-tools-mcp/Dockerfile",
                "render-browser/Dockerfile"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert re.findall(r"^ARG PYTHON_IMAGE=(\S+)$", text, re.MULTILINE) == [python_image], rel
    proxy = (REPO_ROOT / "proxy" / "Dockerfile").read_text(encoding="utf-8")
    assert re.findall(r"^ARG NODE_IMAGE=(\S+)$", proxy, re.MULTILINE) == [node_image]
    setup = (REPO_ROOT / "scripts" / "dev-setup.sh").read_text(encoding="utf-8")
    literals = {"docker-compose.yml": 2, "docker-compose.t1.yml": 1, "scripts/dev-setup.sh": 1}
    for rel, count in literals.items():
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert re.findall(r"\$\{POSTGRES_IMAGE:-([^}]+)\}", text) == [postgres_image] * count, rel
    ci = [tag for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))
          for tag in re.findall(r"^\s*image:\s*(postgres:\S+)$", path.read_text(encoding="utf-8"), re.MULTILINE)]
    assert ci and set(ci) == {postgres_image}, ci
    for key in ("PYTHON_VERSION", "NODE_VERSION"):
        hits = re.findall(rf'{key}="\$\{{{key}:-([^}}]+)\}}"', setup)
        assert hits == [app_config._read_pinned_version(key)], (key, hits)


def test_the_agents_column_default_is_the_platform_default():
    # DDL cannot read a constant: the agents.execution_path default is typed
    # in storage/agents/schema.py and pinned here to DEFAULT_EXECUTION_PATH,
    # defined beside it.
    from storage.agents.schema import DEFAULT_EXECUTION_PATH
    ddl = (_PROXY_DIR / "storage" / "agents" / "schema.py").read_text(encoding="utf-8")
    assert f"execution_path TEXT NOT NULL DEFAULT '{DEFAULT_EXECUTION_PATH}'" in ddl


def _cfg(**over):
    from core.execution_layer import AgentConfig
    base = dict(agent_name="a", interactive=True, execution_target="local",
                sandbox_host_claude_dir="/agents/a/users/u/.codex", resume=False,
                resume_handle="")
    base.update(over)
    return AgentConfig(**base)


def test_resumes_interactive_answers_the_flag_unless_the_engine_resumes_by_a_handle(monkeypatch):
    layers = get_all_layers()
    # Every engine: a non-interactive config keeps the warmup's flag.
    for path, layer in layers.items():
        for flag in (True, False):
            assert layer.resumes_interactive(_cfg(interactive=False, resume=flag)) is flag, path
    # An engine that resumes its session id keeps the flag when interactive too.
    claude = layers["claude-code-cli"]
    assert claude.resumes_interactive(_cfg(resume=True)) is True
    assert claude.resumes_interactive(_cfg(resume=False)) is False
    # Codex resumes by the thread id: on a satellite the handle decides;
    # locally the handle AND its rollout on disk.
    codex = layers["codex-cli"]
    assert codex.resumes_interactive(_cfg(execution_target="mach-1", resume_handle="tid")) is True
    assert codex.resumes_interactive(_cfg(execution_target="mach-1", resume_handle="", resume=True)) is False
    from core.session import codex_rollout_tailer as rollouts
    seen = []
    monkeypatch.setattr(rollouts, "find_rollout",
                        lambda home, tid, agent="": seen.append((home, tid, agent)) or (rollouts.FOUND, "/r"))
    assert codex.resumes_interactive(_cfg(resume_handle="tid")) is True
    assert seen == [("/agents/a/users/u/.codex", "tid", "a")]
    monkeypatch.setattr(rollouts, "find_rollout", lambda home, tid, agent="": (rollouts.MISSING, None))
    assert codex.resumes_interactive(_cfg(resume_handle="tid", resume=True)) is False
    assert codex.resumes_interactive(_cfg(resume_handle="", resume=True)) is False
    # A search that could not decide trusts the handle, as on a machine.
    monkeypatch.setattr(rollouts, "find_rollout", lambda home, tid, agent="": (rollouts.UNDECIDED, None))
    assert codex.resumes_interactive(_cfg(resume_handle="tid")) is True


# --- the tool vocabulary, the provider kinds, the modes --

def test_every_declared_native_tool_name_maps_into_its_role():
    """``behaviour.tools`` is the engine's native vocabulary by role; each name
    must reach a canonical name (``core/events/tool_roles``) of that role
    through the layer's ``canonical_tool_name`` — the binding that lets
    generic code ask a role and never compare a name."""
    for path, layer in get_all_layers().items():
        tools = layer.capabilities.behaviour.tools
        assert tools, f"{path} declares no tools"
        for role, natives in tools.items():
            assert role in tool_roles.ROLES, (path, role)
            assert natives, (path, role)
            for native in natives:
                canonical = layer.canonical_tool_name("", native)
                assert tool_roles.role_of(canonical) == role, (path, role, native, canonical)


def test_nonblocking_question_tools_are_question_tools():
    for path, layer in get_all_layers().items():
        b = layer.capabilities.behaviour
        assert set(b.nonblocking_question_tools) <= set(b.tools.get(tool_roles.QUESTION, ())), path


def test_provider_entries_declare_their_kind_and_paths():
    """``kind`` is one of the platform's; a relay path only on a vendor of an
    engine that takes ``relay`` rows; one id declared by two engines agrees
    on its kind, its api path and (where both name one) its relay path."""
    seen: dict[str, dict] = {}
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        for entry in caps.providers:
            assert entry["kind"] in PROVIDER_KINDS, (path, entry["id"], entry["kind"])
            if entry["relay_path"]:
                assert entry["kind"] == "vendor", (path, entry["id"])
                assert "relay" in caps.auth.auth_types, (path, entry["id"])
                assert entry["relay_path"].startswith("/"), (path, entry["id"])
            if entry["kind"] == "local":
                assert entry["requires_key"] is False, (path, entry["id"])
            prior = seen.setdefault(entry["id"], entry)
            assert prior["kind"] == entry["kind"], (entry["id"], path)
            assert prior["api_path"] == entry["api_path"], (entry["id"], path)
            if prior["relay_path"] and entry["relay_path"]:
                assert prior["relay_path"] == entry["relay_path"], (entry["id"], path)


def test_permission_modes_are_the_platforms():
    for path, layer in get_all_layers().items():
        modes = layer.capabilities.permission_modes
        assert modes, path
        assert set(modes) <= set(PERMISSION_MODES), (path, modes)
        # Declared in the menu's order.
        assert modes == [m for m in PERMISSION_MODES if m in modes], (path, modes)


def test_auto_review_is_offered_only_by_an_engine_with_a_reviewer():
    from core.permission_modes import AUTO_REVIEW_MODE
    caps = {path: layer.capabilities for path, layer in get_all_layers().items()}
    assert AUTO_REVIEW_MODE in caps["claude-code-cli"].permission_modes
    assert AUTO_REVIEW_MODE in caps["codex-cli"].permission_modes
    assert caps["direct-llm"].permission_modes == ["ask", "dontAsk"]


def test_mode_words_enter_as_the_engine_offers_them():
    """A word no engine declares, a word from before 1.9 among them, enters
    as the engine's first mode and reaches Claude Code as its asking word."""
    from core.permission_modes import cli_mode, entry_mode, known_mode
    assert [known_mode(m) for m in ("autoReview", "auto", "judge", "plan", "acceptEdits", "default", "")] == [
        "autoReview", "auto", "judge", "plan", "ask", "ask", "ask"]
    assert entry_mode("autoReview") == "autoReview"
    assert entry_mode("autoReview", ["ask", "dontAsk"]) == "ask"
    assert entry_mode("", ["ask", "dontAsk"]) == "ask"
    assert entry_mode("auto") == "ask"           # never the unattended word from a person
    assert entry_mode("bogus", ["ask", "autoReview"]) == "ask"
    assert entry_mode("acceptEdits") == "ask"
    assert {m: cli_mode(m) for m in ("ask", "autoReview", "dontAsk", "plan", "auto", "acceptEdits")} == {
        "ask": "default", "autoReview": "auto", "dontAsk": "dontAsk", "plan": "plan",
        "auto": "default", "acceptEdits": "default"}


def test_each_engine_says_when_its_own_reviewer_runs(monkeypatch):
    """The hook's live word decides: Claude Code reports ``auto`` in its own
    auto mode; Codex reports ``default`` under on-request, and its reviewer
    runs when the session is in Auto. A call no hook raised
    (the Codex bridge) carries no word: never reviewed. Direct LLM has none."""
    from unittest.mock import MagicMock

    from core.session import session_manager
    layers = get_all_layers()
    cli, codex, direct = layers["claude-code-cli"], layers["codex-cli"], layers["direct-llm"]
    assert cli.engine_reviews("s", "auto") is True
    assert [cli.engine_reviews("s", w) for w in ("", "default", "acceptEdits", "plan")] == [False] * 4
    assert direct.engine_reviews("s", "auto") is False

    remote = MagicMock()
    remote._sessions = {"codex-remote": MagicMock(mode="autoReview")}
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: remote)
    assert codex.engine_reviews("codex-remote", "default") is True
    assert codex.engine_reviews("codex-remote", "bypassPermissions") is False
    assert codex.engine_reviews("codex-remote", "") is False
    remote._sessions["codex-remote"].mode = "ask"
    assert codex.engine_reviews("codex-remote", "default") is False
    assert codex.engine_reviews("held-by-nobody", "default") is False


def test_installed_name_follows_the_binary():
    for path, layer in get_all_layers().items():
        rt = layer.capabilities.runtime
        assert bool(rt.installed_name) == bool(rt.binary), (path, rt.installed_name, rt.binary)


def test_to_dict_carries_the_phase_2_facts():
    for path, layer in get_all_layers().items():
        d = layer.capabilities.to_dict()
        assert "installed_name" in d["runtime"], path
        assert isinstance(d["behaviour"]["tools"], dict), path
        assert all(isinstance(v, list) for v in d["behaviour"]["tools"].values()), path
        assert "nonblocking_question_tools" in d["behaviour"], path
        for entry in d["providers"]:
            assert {"kind", "relay_path", "api_path"} <= set(entry), (path, entry)


def test_every_ladder_follows_the_platform_ladder():
    from core.execution_layer import EFFORT_LADDER
    for path, layer in get_all_layers().items():
        caps = layer.capabilities
        assert _sub_sequence(caps.effort_levels, list(EFFORT_LADDER)), (path, caps.effort_levels)
        for entry in caps.providers:
            assert _sub_sequence(entry["effort_scale"], list(EFFORT_LADDER)), (path, entry["id"])


def test_a_level_folds_down_onto_a_declared_scale():
    from core.execution_layer import fold_effort
    groq = ["low", "medium", "high"]
    assert [fold_effort(lvl, groq) for lvl in ("low", "high", "xhigh", "max", "ultra")] == [
        "low", "high", "high", "high", "high"]
    assert fold_effort("xhigh", []) == "xhigh"            # nothing declared: unchanged
    assert fold_effort("low", ["medium", "high"]) == "medium"   # nothing below: the lowest
    assert fold_effort("none", groq) == "none"            # off the ladder: the map decides


def test_what_the_live_layer_may_ask_each_engine_for():
    """The test rig's live layer provokes a behaviour only on an engine that declares
    it, so a flag flipped to false would turn a broken behaviour into "not
    supported". The five it reads are pinned here and in the rig's own table
    (``rig/live/l10_behaviours.py`` ``DECLARED``): a change is made in both."""
    from core.layers.cli.layer import _CLI_CAPABILITIES
    from core.layers.codex.layer import _CODEX_CAPABILITIES
    from core.layers.direct.layer import _DIRECT_CAPABILITIES

    def read(caps):
        return (caps.supports_subagents, caps.supports_plan_mode, caps.supports_permissions,
                caps.behaviour.supports_background_commands, caps.behaviour.supports_step_descriptions)

    declared = {caps.name: read(caps) for caps in (_CLI_CAPABILITIES, _CODEX_CAPABILITIES, _DIRECT_CAPABILITIES)}
    assert declared == {
        "claude-code-cli": (True, True, True, True, True),
        "codex-cli": (True, True, True, True, False),
        "direct-llm": (False, False, True, False, False),
    }
    for caps in (_CLI_CAPABILITIES, _CODEX_CAPABILITIES, _DIRECT_CAPABILITIES):
        assert not caps.behaviour.supports_background_commands or caps.behaviour.supports_bash
        for key in ("supports_background_commands", "supports_step_descriptions"):
            assert key in caps.to_dict()["behaviour"]


def test_only_an_engine_that_hands_a_tools_sound_on_names_its_line():
    """The listen hook's ``forward`` is the engine's: Codex's script line,
    measured offline (the block handed to ``audio()``, the closing text read,
    the picture handed to ``image()``, a printed result going as text).
    Claude Code saves a tool's audio block to a file and Direct LLM turns it
    into text, so both leave it unset and the hook answers no there."""
    lines = {path: layer.capabilities.behaviour.tool_sound_forward for path, layer in get_all_layers().items()}
    assert {path for path, line in lines.items() if line} == {"codex-cli"}
    assert lines["codex-cli"] == (
        "In your script hand it on with audio(r.content[0]) and read this text with "
        "text(r.content[r.content.length - 1].text); never print r itself. "
        "With frames, hand the picture on with image(r.content[1]).")
    assert "tool_sound_forward" not in LayerCapabilities("d", "D").to_dict()["behaviour"]
