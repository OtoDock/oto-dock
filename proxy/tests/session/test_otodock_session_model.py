"""The model an ``otodock`` session runs (``otodock_session._model_for_path``):
read as a chat's model is, on the engine the session runs, and never the
engine's first registry row, which on Claude Code is its dearest model."""

import pytest

import config as app_config
from core.session.otodock_session import _model_for_path
from storage.agents import agent_store
from storage.billing import subscription_store


@pytest.fixture
def synced(temp_db):
    from core.session.session_manager import get_all_capabilities
    for path, caps in get_all_capabilities().items():
        subscription_store.sync_builtin_models(path, caps.get("models", []))
    agent_store.create_agent("otodock-model", "Otodock Model", execution_path="codex-cli")
    return temp_db


def _first_row(path: str) -> str:
    return next(o["value"] for o in app_config.get_layer_models(path) if o.get("value"))


@pytest.mark.usefixtures("synced")
class TestTheOtodockSessionsModel:
    def test_an_otodock_session_off_its_engine_takes_the_engines_default(self):
        # A model of another engine, and none at all on an agent whose own
        # engine is another: the agent's model for this engine.
        expected = app_config.get_cli_model("otodock-model", layer="claude-code-cli")
        assert _model_for_path("otodock-model", "claude-code-cli", "gpt-6.2-sol") == expected
        assert _model_for_path("otodock-model", "claude-code-cli", "") == expected
        assert expected != _first_row("claude-code-cli")

    def test_an_otodock_session_reads_a_retired_model_as_its_successor(self):
        assert _model_for_path("otodock-model", "claude-code-cli", "claude-opus-5") == "claude-opus-5-5"
        assert _model_for_path("otodock-model", "codex-cli", "gpt-6.2-astra") == "gpt-6.3-astra"

    def test_a_model_its_engine_offers_is_kept(self):
        assert _model_for_path("otodock-model", "codex-cli", "gpt-6.3-astra") == "gpt-6.3-astra"
