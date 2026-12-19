"""Every Codex run names its model.

A Codex started with no model runs Codex's own default (GPT-6.3 Astra on
0.177.4, four times the price of the engine's declared default), and its
sub-agents take their parent's model. So every builder of a session hands the
engine a model: the chat's or the run's pin, else the agent's model for the
engine the session runs on, which one owner resolves (``resolve_agent_model``
and ``resolve_run_model``: the engine's declared ``ModelPolicy.default_model``
first, never an empty answer). A local model's run keeps its own model.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import config
from core import placement
from core.session.session_manager import get_layer_capabilities
from storage.agents import agent_store
from storage.billing import subscription_store

CODEX = "codex-cli"
LOCAL_MODEL = "qwen3.6-35b-a3b"


def _declared() -> str:
    return get_layer_capabilities(CODEX).model_policy.default_model


def _rows() -> list[dict]:
    """Codex's rows as the store returns them: a frontier tier above the
    declared default, the default, a tier below it and a local model."""
    return [
        {"model_id": "gpt-6.3-astra", "provider": "openai", "is_builtin": True,
         "enabled": True, "tier": 1, "created_at": "2026-01-01"},
        {"model_id": _declared(), "provider": "openai", "is_builtin": True,
         "enabled": True, "tier": 2, "created_at": "2026-01-01"},
        {"model_id": "gpt-6.1-terra", "provider": "openai", "is_builtin": True,
         "enabled": True, "tier": 3, "created_at": "2026-01-01"},
        {"model_id": LOCAL_MODEL, "provider": "openai_compatible", "is_builtin": False,
         "enabled": True, "created_at": "2026-09-05"},
    ]


@pytest.fixture
def codex_rows(monkeypatch):
    """An agent with no pin of its own on Codex, an OpenAI pool."""
    agent = {"execution_path": CODEX, "default_model": ""}
    monkeypatch.setattr(agent_store, "get_agent", lambda name: agent)
    monkeypatch.setattr(subscription_store, "list_models", lambda layer=None: [dict(m) for m in _rows()])
    monkeypatch.setattr(subscription_store, "list_platform_pool",
                        lambda layer=None, provider=None: [{"provider": "openai"}])
    return agent


def test_an_empty_pin_gets_the_engines_declared_default(codex_rows):
    """No pin, an empty pin, the run's and the chat's resolution alike: the
    engine's declared default, never an empty answer and never the tier
    above it."""
    declared = _declared()
    assert declared and declared != "gpt-6.3-astra"
    assert config.resolve_agent_model("caller", layer=CODEX) == declared
    assert config.get_cli_model("caller", layer=CODEX) == declared
    for pin in (None, ""):
        assert config.resolve_run_model("caller", pin, layer=CODEX) == declared
    assert config.resolve_run_model("caller", None) == declared


def test_a_local_models_run_keeps_its_own_model(codex_rows):
    assert config.resolve_run_model("caller", LOCAL_MODEL, layer=CODEX) == LOCAL_MODEL
    codex_rows["default_model"] = LOCAL_MODEL
    assert config.resolve_agent_model("caller", layer=CODEX) == LOCAL_MODEL


# ---------------------------------------------------------------------------
# Each builder asks the owner for the engine the session runs on
# ---------------------------------------------------------------------------

@pytest.fixture
def owner(monkeypatch):
    """The owner as the builders call it, recording the engine asked for."""
    asked: list[tuple[str, str | None]] = []

    def _cli(agent, layer=None):
        asked.append(("chat", layer))
        return _declared()

    def _run(agent, override, layer=None):
        asked.append(("run", layer))
        return override or _declared()
    monkeypatch.setattr(config, "get_cli_model", _cli)
    monkeypatch.setattr(config, "resolve_run_model", _run)
    monkeypatch.setattr(config, "get_cli_effort", lambda agent: "high")
    return asked


def test_a_chats_session_with_no_model_gets_the_engines(owner):
    """A person's chat, a terminal, a resume and a compute machine's start
    (``build_agent_config``)."""
    from core.config.config_builder import _model_and_effort
    assert _model_and_effort("a", "", CODEX) == (_declared(), "high")
    assert owner == [("chat", CODEX)]
    assert _model_and_effort("a", LOCAL_MODEL, CODEX)[0] == LOCAL_MODEL


def test_a_tasks_run_with_no_pin_gets_the_engines(owner, monkeypatch):
    from core.config import task_config_builder
    monkeypatch.setattr(task_config_builder, "task_run_mode", lambda task: "")
    task = SimpleNamespace(override_model=None, override_execution_mode=None)
    model, _effort, _interactive = task_config_builder._task_run_settings("a", task, CODEX, "")
    assert model == _declared() and owner == [("run", CODEX)]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_model, runs", [("", None), (None, None), ("gpt-6.1-terra", "gpt-6.1-terra"),
                                              (LOCAL_MODEL, LOCAL_MODEL)])
async def test_a_wakes_session_with_no_model_gets_the_chats_engines(owner, monkeypatch, chat_model, runs):
    """A delegated result or a wake that starts a chat's session again: the
    chat's model, else the agent's for the chat's engine, the one the
    session's seat is drawn for too."""
    from core.config import task_config_builder
    from core.sandbox import sandbox
    from services.engines import subscription_pool
    from services.scheduler import wake_session
    from storage import remote_store
    drawn: list[str] = []

    async def _none(*_a, **_k):
        return None

    async def _empty(*_a, **_k):
        return []

    def _seat(*_a, model="", **_k):
        drawn.append(model)
        return "sub-1", {}
    monkeypatch.setattr(remote_store, "placement_of", lambda *_a: placement.PlacementCapabilities())
    monkeypatch.setattr(remote_store, "get_target_browser_settings",
                        lambda _p: remote_store.BrowserTargetSettings())
    monkeypatch.setattr(wake_session, "_wake_visibility",
                        lambda *_a, **_k: SimpleNamespace(mount_username="", mount_scope="agent"))
    monkeypatch.setattr(task_config_builder, "build_delivery_security_context", _none)
    monkeypatch.setattr(wake_session, "_wake_delegation_targets", lambda *_a: [])
    monkeypatch.setattr(wake_session, "_wake_mcp_build", lambda *_a, **_k: (None, {}, {}, {}, set()))
    monkeypatch.setattr(wake_session, "_wake_dynamic_contexts", _empty)
    monkeypatch.setattr(wake_session, "_wake_prompt", lambda *_a, **_k: "")
    monkeypatch.setattr(wake_session, "_wake_credential_env", lambda *_a, **_k: (None, {}, {}, 0))
    monkeypatch.setattr(sandbox, "ensure_persistent_agent_dir", lambda *_a, **_k: "/tmp/engine-folder")
    monkeypatch.setattr(agent_store, "get_agent", lambda _a: {})
    monkeypatch.setattr(subscription_pool, "resolve_subscription_env", _seat)
    row = {"id": "c-1"} if chat_model is None else {"id": "c-1", "model": chat_model}
    built = await wake_session._wake_built_config(
        "s-1", "agent-a", user_sub="", role="editor", chat_id="c-1", chat_row=row,
        exec_path=CODEX, target=placement.LOCAL, username="", fresh=False,
        permission_mode="dontAsk", client_type="", woken=True)
    want = runs or _declared()
    assert built is not None and built.model == want and drawn == [want]
    assert owner == ([] if runs else [("chat", CODEX)])
