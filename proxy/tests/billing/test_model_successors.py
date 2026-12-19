"""Retired-model succession (2026-09-24, the CLI-upgrade lane).

``config.MODEL_SUCCESSORS`` is walked at boot by
``subscription_store.remap_retired_models``: every persisted pin of a retired
id lands on the END of its chain whatever the dict's order, and an id an admin
has re-added as a custom row is left alone. The pins the walk never sees
resolve through ``config.successor_model`` at read time.

Run: env TEST_DATABASE_URL=... venv/bin/python -m pytest tests/billing/test_model_successors.py -q
"""

import pytest

import config as app_config
from storage.agents import agent_store
from storage.billing import subscription_store


def test_successor_model_follows_the_chain_to_its_end():
    # Opus 4.8 → Opus 5 → Opus 5.5: the intermediate id is retired too.
    assert app_config.successor_model("claude-opus-4-8[1m]") == "claude-opus-5-5"
    assert app_config.successor_model("claude-opus-5") == "claude-opus-5-5"
    # 5.6 Sol → GPT-6 Sol → GPT-6.1 Sol → GPT-6.2 Sol; Sonnet 5 → Sonnet 5.5.
    assert app_config.successor_model("gpt-5.6-sol") == "gpt-6.2-sol"
    assert app_config.successor_model("gpt-6-sol") == "gpt-6.2-sol"
    assert app_config.successor_model("gpt-6.1-sol") == "gpt-6.2-sol"
    # GPT-6 Astra → GPT-6.2 Astra → GPT-6.3 Astra.
    assert app_config.successor_model("gpt-6-astra") == "gpt-6.3-astra"
    assert app_config.successor_model("gpt-6.2-astra") == "gpt-6.3-astra"
    assert app_config.successor_model("gpt-5.6-luna") == "gpt-6-luna"
    assert app_config.successor_model("claude-sonnet-5") == "claude-sonnet-5-5"
    assert app_config.successor_model("claude-haiku-4-5") == "claude-haiku-5-5"
    # 5.6 Terra → 6.1 Terra on both engines; Qwen 3.6 → Qwen 3.8 on Groq.
    # Fable 5 → Fable 5.1 → Fable 5.2.
    assert app_config.successor_model("claude-fable-5") == "claude-fable-5-2"
    assert app_config.successor_model("claude-fable-5-1") == "claude-fable-5-2"
    assert app_config.successor_model("gpt-5.6-terra") == "gpt-6.1-terra"
    assert app_config.successor_model("qwen/qwen3.6-27b") == "qwen/qwen3.8-27b"
    # A current id, a custom id and nothing pass through unchanged.
    assert app_config.successor_model("claude-opus-5-5") == "claude-opus-5-5"
    assert app_config.successor_model("my-custom") == "my-custom"
    assert app_config.successor_model("") == ""


def test_successor_model_is_cycle_safe(monkeypatch):
    monkeypatch.setattr("configuration.models.MODEL_SUCCESSORS", {"a": "b", "b": "a"})
    assert app_config.successor_model("a") in {"a", "b"}


def test_every_successor_is_a_current_builtin_and_every_retired_id_is_not():
    for old, new in app_config.MODEL_SUCCESSORS.items():
        end = app_config.successor_model(old)
        assert end in app_config.MODEL_REGISTRY, (old, end)
        assert old not in app_config.MODEL_REGISTRY, old
        assert new != old


# The retired rows as the registry carried them on their last day: the
# successors are judged against these, since the rows themselves are gone.
_GPT_5_6_TERRA = {"pricing": (2.0, 12.0, 2.50, 0.20), "layers": {"codex-cli", "direct-llm"},
                  "context_window": 1_050_000, "tier": 3,
                  "good_at": "drafting, summaries and bounded analysis"}
_QWEN_3_6 = {"pricing": (0.60, 3.00, 0.0, 0.30), "layers": {"direct-llm"},
             "context_window": 131_072, "tier": 4,
             "good_at": "general-purpose answers served on Groq"}
_FABLE_5_1 = {"pricing": (10.0, 50.0, 12.50, 0.25), "layers": {"claude-code-cli"},
              "context_window": 1_000_000, "tier": 1,
              "good_at": "complex coding, architecture, subtle bugs, judgement calls and long autonomous work"}
_GPT_6_2_ASTRA = {"pricing": (8.0, 40.0, 10.0, 0.40), "layers": {"codex-cli"},
                  "context_window": 1_050_000, "long_context": (272_000, 2.0, 1.5), "tier": 1,
                  "good_at": "complex coding, architecture, subtle bugs, judgement calls and long autonomous work"}


def test_fable_5_2_succeeds_fable_5_1_losslessly():
    # A fifth cheaper on every element, on Claude Code alone as before (kept
    # off Direct LLM), the same window, tier, flags and good-at line.
    e = app_config.MODEL_REGISTRY["claude-fable-5-2"]
    assert e["provider"] == "anthropic" and set(e["layers"]) == _FABLE_5_1["layers"]
    assert e["tier"] == _FABLE_5_1["tier"] and e["good_at"] == _FABLE_5_1["good_at"]
    assert e["context_window"] == _FABLE_5_1["context_window"]
    assert e["pricing"] == (8.0, 40.0, 10.0, 0.20)
    assert all(new < old for new, old in zip(e["pricing"], _FABLE_5_1["pricing"], strict=True))
    assert e["supports_reasoning"] and e["supports_xhigh"] and e["server_tools"]
    assert not e.get("supports_ultra") and not e.get("long_context")
    assert app_config.get_model_tier("claude-fable-5-2")[0] == 1


def test_gpt_6_3_astra_succeeds_gpt_6_2_astra_losslessly():
    # OpenAI's page: $8 in, $0.40 cached, $40 out, $10 for a 30-minute cache
    # write; $16 / $0.80 / $60 past 272K input, the whole request. 6.2 Astra's
    # tuple exactly, on Codex alone (no relay row), tier 1, ultra.
    e = app_config.MODEL_REGISTRY["gpt-6.3-astra"]
    assert e["label"] == "GPT-6.3 Astra" and e["provider"] == "openai"
    assert set(e["layers"]) == _GPT_6_2_ASTRA["layers"]
    assert e["tier"] == _GPT_6_2_ASTRA["tier"] and e["good_at"] == _GPT_6_2_ASTRA["good_at"]
    assert e["context_window"] == _GPT_6_2_ASTRA["context_window"]
    assert e["pricing"] == _GPT_6_2_ASTRA["pricing"]
    assert e["long_context"] == _GPT_6_2_ASTRA["long_context"]
    assert e["supports_reasoning"] and e["supports_xhigh"] and e["supports_ultra"]
    assert not e.get("server_tools")
    assert "gpt-6.2-astra" not in app_config.MODEL_REGISTRY
    assert app_config.MODEL_SUCCESSORS["gpt-6.2-astra"] == "gpt-6.3-astra"
    assert app_config.price_usage("gpt-6.3-astra", input_tokens=272_001, output_tokens=1_000) == pytest.approx(
        (272_001 * 16.0 + 1_000 * 60.0) / 1_000_000)
    # The Codex default and Auto stay GPT-6.2 Sol: a frontier model is a choice.
    from core.layers.codex.layer import _CODEX_CAPABILITIES
    assert _CODEX_CAPABILITIES.model_policy.default_model == "gpt-6.2-sol"


def test_gpt_6_1_terra_succeeds_gpt_5_6_terra_losslessly():
    e = app_config.MODEL_REGISTRY["gpt-6.1-terra"]
    assert e["provider"] == "openai" and set(e["layers"]) == _GPT_5_6_TERRA["layers"]
    assert e["tier"] == _GPT_5_6_TERRA["tier"] and e["good_at"] == _GPT_5_6_TERRA["good_at"]
    assert e["context_window"] == _GPT_5_6_TERRA["context_window"]
    # Cheaper on every element, and the same 272k tier multiplies both alike.
    assert all(new < old for new, old in zip(e["pricing"], _GPT_5_6_TERRA["pricing"], strict=True))
    assert app_config.get_model_long_context("gpt-6.1-terra") == (272_000, 2.0, 1.5)
    assert e["supports_reasoning"] and e["supports_xhigh"] and e["supports_ultra"]
    assert e["server_tools"]


def test_qwen_3_8_succeeds_qwen_3_6_at_a_third_more():
    # The one successor that is not lossless: the same engine, window, flags
    # and tier, at Groq's new price.
    e = app_config.MODEL_REGISTRY["qwen/qwen3.8-27b"]
    assert e["provider"] == "groq" and set(e["layers"]) == _QWEN_3_6["layers"]
    assert e["tier"] == _QWEN_3_6["tier"] and e["good_at"] == _QWEN_3_6["good_at"]
    assert e["context_window"] == _QWEN_3_6["context_window"]
    assert not e.get("supports_reasoning") and not e.get("server_tools")
    old_in, old_out, _, old_cr = _QWEN_3_6["pricing"]
    p_in, p_out, p_cw, p_cr = e["pricing"]
    assert (p_in, p_out, p_cw, p_cr) == (0.80, 4.00, 0.0, 0.40)
    assert p_in == pytest.approx(old_in * 4 / 3) and p_out == pytest.approx(old_out * 4 / 3)
    # Groq bills a cached input token at half; it caches no Qwen model today.
    assert p_cr == p_in / 2 and old_cr == old_in / 2
    assert app_config.price_usage("qwen/qwen3.8-27b", input_tokens=10_000, output_tokens=2_000) == (
        pytest.approx((10_000 * 0.80 + 2_000 * 4.00) / 1_000_000))


def test_haiku_5_5_succeeds_haiku_4_5_losslessly():
    # Haiku 4.5's tuple was (1.0, 5.0, 1.25, 0.10) on direct-llm with a 200K
    # window: the successor is cheaper on every element even at its upper
    # tier, serves both engines, and keeps the retired row's provider.
    e = app_config.MODEL_REGISTRY["claude-haiku-5-5"]
    assert e["provider"] == "anthropic" and e["tier"] == 4
    assert set(e["layers"]) >= {"claude-code-cli", "direct-llm"}
    assert e["context_window"] >= 200_000
    over, in_m, out_m = app_config.get_model_long_context("claude-haiku-5-5")
    assert (over, in_m, out_m) == (100_000, 5.0, 5.0)
    p_in, p_out, p_cw, p_cr = e["pricing"]
    assert (p_in * in_m, p_out * out_m, p_cw * in_m, p_cr * in_m) <= (1.0, 5.0, 1.25, 0.10)
    assert e["supports_reasoning"] and e["supports_xhigh"] and e["server_tools"]
    # No other builtin is priced by prompt length.
    assert app_config.get_model_long_context("claude-sonnet-5-5") == (0, 1.0, 1.0)
    assert app_config.get_model_long_context("no-such-model") == (0, 1.0, 1.0)


def test_price_usage_applies_the_long_context_tier_to_every_token():
    cost = app_config.price_usage
    # Under the line: the base tuple ($0.10 / $0.50 / $0.125 / $0.01 per 1M).
    assert cost("claude-haiku-5-5", input_tokens=50_000, output_tokens=1_000,
                cache_write_tokens=20_000, cache_read_tokens=30_000) == (
        50_000 * 0.10 + 1_000 * 0.50 + 20_000 * 0.125 + 30_000 * 0.01) / 1_000_000
    # Past it (input + cache reads + cache writes = 100,001): x5 on every element.
    assert cost("claude-haiku-5-5", input_tokens=50_001, output_tokens=1_000,
                cache_write_tokens=20_000, cache_read_tokens=30_000) == (
        50_001 * 0.50 + 1_000 * 2.50 + 20_000 * 0.625 + 30_000 * 0.05) / 1_000_000
    # Exactly on the line is under it; a model without a tier never multiplies.
    assert cost("claude-haiku-5-5", input_tokens=100_000) == 100_000 * 0.10 / 1_000_000
    assert cost("claude-sonnet-5-5", input_tokens=900_000, output_tokens=10) == (
        900_000 * 2.0 + 10 * 10.0) / 1_000_000


def test_several_requests_are_priced_each_against_its_own_line(monkeypatch):
    """Two Haiku 5.5 requests of 60K prompt each pass its 100K line only
    together: each is priced at the base tuple, never the sum at 5x."""
    from configuration import models as models_mod
    one = app_config.RequestTokens(input_tokens=10_000, output_tokens=1_000,
                                   cache_write_tokens=20_000, cache_read_tokens=30_000)
    alone = app_config.price_usage("claude-haiku-5-5", **one._asdict())
    assert app_config.price_requests("claude-haiku-5-5", requests=[one, one]) == pytest.approx(2 * alone)
    both = app_config.sum_requests([one, one])
    assert both == app_config.RequestTokens(20_000, 2_000, 40_000, 60_000)
    assert app_config.price_usage("claude-haiku-5-5", **both._asdict()) == pytest.approx(10 * alone)
    assert app_config.price_requests("claude-haiku-5-5", requests=[]) == 0.0
    assert app_config.sum_requests([]) == app_config.RequestTokens()
    # Rates given: no store read, also not once per request.
    monkeypatch.setattr(models_mod, "get_model_pricing", lambda *a: pytest.fail("store read"))
    rates = (0.10, 0.50, 0.125, 0.01)
    assert app_config.price_requests("claude-haiku-5-5", requests=[one, one], rates=rates) == pytest.approx(
        2 * alone)
    # Without them, read once for all the requests.
    reads = []
    monkeypatch.setattr(models_mod, "get_model_pricing", lambda *a: reads.append(a) or rates)
    app_config.price_requests("claude-haiku-5-5", requests=[one, one, one])
    assert len(reads) == 1


def test_the_gpt_rows_carry_their_window_and_the_272k_tier():
    # OpenAI bills the WHOLE request at 2x input / 1.5x output once its input
    # passes 272K; the rows carried that line as their window until the tier
    # could be priced, now they carry the vendor's 1.05M window and the tier.
    for model in ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna"):
        assert app_config.MODEL_REGISTRY[model]["context_window"] == 1_050_000, model
        assert app_config.get_model_long_context(model) == (272_000, 2.0, 1.5), model
    cost = app_config.price_usage
    # 6.1 Terra ($1 / $5 / $1.25 / $0.05): under the line the base tuple, one
    # token past it every rate at its multiplier, output at 1.5x.
    assert cost("gpt-6.1-terra", input_tokens=200_000, output_tokens=1_000,
                cache_write_tokens=10_000, cache_read_tokens=62_000) == pytest.approx(
        (200_000 * 1.0 + 1_000 * 5.0 + 10_000 * 1.25 + 62_000 * 0.05) / 1_000_000)
    assert cost("gpt-6.1-terra", input_tokens=200_001, output_tokens=1_000,
                cache_write_tokens=10_000, cache_read_tokens=62_000) == pytest.approx(
        (200_001 * 2.0 + 1_000 * 7.5 + 10_000 * 2.50 + 62_000 * 0.10) / 1_000_000)
    # 6.1 Sol ($2 / $10 / $2.50 / $0.10), the same line.
    assert cost("gpt-6.1-sol", input_tokens=272_000, output_tokens=1_000) == pytest.approx(
        (272_000 * 2.0 + 1_000 * 10.0) / 1_000_000)
    assert cost("gpt-6.1-sol", input_tokens=272_001, output_tokens=1_000) == pytest.approx(
        (272_001 * 4.0 + 1_000 * 15.0) / 1_000_000)


def _pin(slug: str) -> str:
    agent_store._invalidate_cache()  # the walk writes raw SQL under the cache
    return (agent_store.get_agent(slug) or {}).get("default_model") or ""


@pytest.mark.usefixtures("temp_db")
class TestBootWalk:
    def test_a_chained_pin_lands_on_the_end_whatever_the_dict_order(self):
        agent_store.create_agent("walk-a", "Walk A", execution_path="claude-code-cli",
                                 default_model="claude-opus-4-8[1m]")
        agent_store.create_agent("walk-b", "Walk B", execution_path="claude-code-cli",
                                 default_model="claude-opus-5")
        # The chain's later link listed FIRST — insertion order must not matter.
        remapped = subscription_store.remap_retired_models({
            "claude-opus-5": "claude-opus-5-5",
            "claude-opus-4-8[1m]": "claude-opus-5",
        })
        assert _pin("walk-a") == "claude-opus-5-5"
        assert _pin("walk-b") == "claude-opus-5-5"
        assert remapped["claude-opus-5"] >= 1 and remapped["claude-opus-4-8[1m]"] >= 1

    def test_the_walk_refreshes_the_agent_cache_it_wrote_under(self):
        # The agents API answers from an in-process cache; the walk writes
        # the rows with SQL. A boot that read the agents before the walk (the
        # scheduler's reconcile does) kept serving the retired id, and the
        # dashboard seeded new chats from the first offered model instead
        # (Fable 5.1 for a Sonnet default).
        agent_store.create_agent("walk-e", "Walk E", execution_path="claude-code-cli",
                                 default_model="claude-opus-5")
        assert (agent_store.get_agent("walk-e") or {}).get("default_model") == "claude-opus-5"  # cached
        subscription_store.remap_retired_models({"claude-opus-5": "claude-opus-5-5"})
        assert (agent_store.get_agent("walk-e") or {}).get("default_model") == "claude-opus-5-5"

    def test_a_retired_id_an_admin_re_added_keeps_its_pins(self):
        subscription_store.add_model("claude-code-cli", "claude-opus-5", "Opus 5 (kept)",
                                     provider="anthropic", is_builtin=False)
        agent_store.create_agent("walk-c", "Walk C", execution_path="claude-code-cli",
                                 default_model="claude-opus-5")
        assert subscription_store.custom_model_exists("claude-opus-5")
        assert not subscription_store.custom_model_exists("claude-opus-5-5")
        remapped = subscription_store.remap_retired_models({"claude-opus-5": "claude-opus-5-5"})
        assert remapped["claude-opus-5"] == 0
        assert _pin("walk-c") == "claude-opus-5"

    def test_a_custom_model_keeps_a_retired_id_on_its_own_engine_alone(self):
        from storage import database as task_store
        subscription_store.add_model("direct-llm", "claude-opus-5", "Opus 5 (kept)",
                                     provider="anthropic", is_builtin=False)
        agent_store.create_agent("walk-f", "Walk F", execution_path="claude-code-cli",
                                 default_model="claude-opus-5")
        task_store.create_chat("walk-f-cli", "user-a", "walk-f", model="claude-opus-5",
                               execution_path="claude-code-cli")
        task_store.create_chat("walk-f-direct", "user-a", "walk-f", model="claude-opus-5",
                               execution_path="direct-llm")
        task_store.create_chat("walk-f-unset", "user-a", "walk-f", model="claude-opus-5")
        subscription_store.remap_retired_models({"claude-opus-5": "claude-opus-5-5"})
        assert _pin("walk-f") == "claude-opus-5-5"
        assert task_store.get_chat("walk-f-cli")["model"] == "claude-opus-5-5"
        assert task_store.get_chat("walk-f-unset")["model"] == "claude-opus-5-5"
        assert task_store.get_chat("walk-f-direct")["model"] == "claude-opus-5"

    def test_an_agents_pin_stays_when_any_engine_it_allows_keeps_the_id(self):
        subscription_store.add_model("direct-llm", "claude-opus-5", "Opus 5 (kept)",
                                     provider="anthropic", is_builtin=False)
        agent_store.create_agent("walk-g", "Walk G", execution_path="claude-code-cli",
                                 default_model="claude-opus-5")
        agent_store.update_agent("walk-g", execution_paths='["direct-llm"]')
        subscription_store.remap_retired_models({"claude-opus-5": "claude-opus-5-5"})
        assert _pin("walk-g") == "claude-opus-5"

    def test_the_read_rule_follows_the_walk_per_engine(self):
        subscription_store.add_model("direct-llm", "claude-opus-5", "Opus 5 (kept)",
                                     provider="anthropic", is_builtin=False)
        assert app_config.live_model_id("claude-opus-5", "direct-llm") == "claude-opus-5"
        assert app_config.live_model_id("claude-opus-5", "claude-code-cli") == "claude-opus-5-5"
        # A pin whose engine is decided later keeps the id while any engine keeps it.
        assert app_config.live_model_id("claude-opus-5") == "claude-opus-5"

    def test_the_walk_is_idempotent_and_survives_one_bad_entry(self, monkeypatch):
        agent_store.create_agent("walk-d", "Walk D", execution_path="codex-cli",
                                 default_model="gpt-5.6-luna")
        real = subscription_store.remap_retired_model

        def _boom(old_id, new_id, *, kept_on=None):
            if old_id == "explodes":
                raise RuntimeError("db hiccup")
            return real(old_id, new_id, kept_on=kept_on)

        monkeypatch.setattr(subscription_store, "remap_retired_model", _boom)
        first = subscription_store.remap_retired_models({"explodes": "x", "gpt-5.6-luna": "gpt-6-luna"})
        second = subscription_store.remap_retired_models({"gpt-5.6-luna": "gpt-6-luna"})
        assert first == {"gpt-5.6-luna": 1} and second == {"gpt-5.6-luna": 0}
        assert _pin("walk-d") == "gpt-6-luna"

    def test_the_walk_moves_terra_qwen_and_fable_pins_in_every_column(self):
        # The registry's own table, on a DB whose builtin rows are synced the
        # way boot syncs them: an agent's default, a chat's model and a
        # task's model, each on a retired id, land on the successor.
        from core.session.session_manager import get_all_capabilities
        from storage import database as db
        for path, caps in get_all_capabilities().items():
            subscription_store.sync_builtin_models(path, caps.get("models", []))
        offered = {m["model_id"] for m in subscription_store.list_models("direct-llm")}
        assert {"gpt-6.1-terra", "gpt-6.2-sol", "qwen/qwen3.8-27b"} <= offered
        assert not offered & {"gpt-5.6-terra", "qwen/qwen3.6-27b", "gpt-6.1-sol"}
        codex = {m["model_id"] for m in subscription_store.list_models("codex-cli")}
        assert {"gpt-6.2-sol", "gpt-6.3-astra"} <= codex
        assert not codex & {"gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-astra"}
        claude = {m["model_id"] for m in subscription_store.list_models("claude-code-cli")}
        assert "claude-fable-5-2" in claude and "claude-fable-5-1" not in claude
        agent_store.create_agent("walk-t", "Walk T", execution_path="codex-cli",
                                 default_model="gpt-5.6-terra")
        db.create_chat("walk-t-chat", "u-walk", "walk-t", model="gpt-5.6-terra",
                       execution_path="direct-llm")
        db.create_dynamic_task("walk-t-task", "walk-t", "t", "go", "default", "one-time",
                               None, None, None, 600, "u-walk",
                               override_model="qwen/qwen3.6-27b",
                               override_execution_path="direct-llm")
        remapped = subscription_store.remap_retired_models(app_config.MODEL_SUCCESSORS)
        assert remapped["gpt-5.6-terra"] == 2 and remapped["qwen/qwen3.6-27b"] == 1
        assert _pin("walk-t") == "gpt-6.1-terra"
        assert (db.get_chat("walk-t-chat") or {}).get("model") == "gpt-6.1-terra"
        from storage.pg import get_conn
        with get_conn() as conn:
            row = conn.execute("SELECT override_model FROM dynamic_tasks WHERE id = %s",
                               ("walk-t-task",)).fetchone()
        assert row["override_model"] == "qwen/qwen3.8-27b"

        agent_store.create_agent("walk-f", "Walk F", execution_path="claude-code-cli",
                                 default_model="claude-fable-5-1")
        db.create_chat("walk-f-chat", "u-walk", "walk-f", model="claude-fable-5-1",
                       execution_path="claude-code-cli")
        db.create_dynamic_task("walk-f-task", "walk-f", "t", "go", "default", "one-time",
                               None, None, None, 600, "u-walk",
                               override_model="claude-fable-5",
                               override_execution_path="claude-code-cli")
        remapped = subscription_store.remap_retired_models(app_config.MODEL_SUCCESSORS)
        assert remapped["claude-fable-5-1"] == 2 and remapped["claude-fable-5"] == 1
        assert _pin("walk-f") == "claude-fable-5-2"
        assert (db.get_chat("walk-f-chat") or {}).get("model") == "claude-fable-5-2"
        with get_conn() as conn:
            row = conn.execute("SELECT override_model FROM dynamic_tasks WHERE id = %s",
                               ("walk-f-task",)).fetchone()
        assert row["override_model"] == "claude-fable-5-2"

        # GPT-6.2 Sol and the Astra chain: every column, the wrap-up's pin included.
        from storage.agents import outside_store
        agent_store.create_agent("walk-s", "Walk S", execution_path="codex-cli",
                                 default_model="gpt-6.1-sol")
        db.create_chat("walk-s-chat", "u-walk", "walk-s", model="gpt-6.1-sol",
                       execution_path="direct-llm")
        db.create_dynamic_task("walk-s-task", "walk-s", "t", "go", "default", "one-time",
                               None, None, None, 600, "u-walk",
                               override_model="gpt-6-astra",
                               override_execution_path="codex-cli")
        outside_store.update("walk-s", wrapup_model="gpt-6.1-sol")
        remapped = subscription_store.remap_retired_models(app_config.MODEL_SUCCESSORS)
        assert remapped["gpt-6.1-sol"] == 3 and remapped["gpt-6-astra"] == 1
        assert _pin("walk-s") == "gpt-6.2-sol"
        assert (db.get_chat("walk-s-chat") or {}).get("model") == "gpt-6.2-sol"
        assert outside_store.get_wrapup("walk-s")["wrapup_model"] == "gpt-6.2-sol"
        with get_conn() as conn:
            row = conn.execute("SELECT override_model FROM dynamic_tasks WHERE id = %s",
                               ("walk-s-task",)).fetchone()
        assert row["override_model"] == "gpt-6.3-astra"


def _codex_rows(astra: str, label: str) -> list[dict]:
    """The Codex rows a start syncs, the Astra row under ``astra``: an
    install before the move synced GPT-6.2 Astra where 6.3 is."""
    return [{**m, "value": astra, "label": label} if m["value"] == "gpt-6.3-astra" else m
            for m in app_config.get_layer_models("codex-cli")]


def _codex_row(model_id: str) -> dict:
    return next((m for m in subscription_store.list_models("codex-cli") if m["model_id"] == model_id), {})


def _before_the_move() -> None:
    subscription_store.sync_builtin_models("codex-cli", _codex_rows("gpt-6.2-astra", "GPT-6.2 Astra"))
    assert _codex_row("gpt-6.2-astra")["is_builtin"] is True and not _codex_row("gpt-6.3-astra")


def _first_start() -> None:
    """What startup.py does with the registry: the sync, then the walk."""
    subscription_store.sync_builtin_models("codex-cli", app_config.get_layer_models("codex-cli"),
                                           app_config.MODEL_SUCCESSORS)
    subscription_store.remap_retired_models(app_config.MODEL_SUCCESSORS)


def _task_model(task_id: str) -> str:
    from storage.pg import get_conn
    with get_conn() as conn:
        row = conn.execute("SELECT override_model FROM dynamic_tasks WHERE id = %s", (task_id,)).fetchone()
    return row["override_model"]


@pytest.mark.usefixtures("temp_db")
class TestTheAstraMove:
    """GPT-6.3 Astra replaces GPT-6.2 Astra on an install that synced 6.2."""

    def test_every_pin_on_6_2_or_6_astra_moves_to_6_3_at_the_first_start(self):
        from storage import database as db
        from storage.agents import outside_store
        _before_the_move()
        agent_store.create_agent("astra-a", "Astra A", execution_path="codex-cli",
                                 default_model="gpt-6.2-astra")
        db.create_chat("astra-a-chat", "u-astra", "astra-a", model="gpt-6.2-astra",
                       execution_path="codex-cli")
        db.create_dynamic_task("astra-a-task", "astra-a", "t", "go", "default", "one-time",
                               None, None, None, 600, "u-astra",
                               override_model="gpt-6.2-astra", override_execution_path="codex-cli")
        outside_store.update("astra-a", wrapup_model="gpt-6.2-astra")
        agent_store.create_agent("astra-b", "Astra B", execution_path="codex-cli",
                                 default_model="gpt-6-astra")
        _first_start()
        assert _pin("astra-a") == "gpt-6.3-astra" and _pin("astra-b") == "gpt-6.3-astra"
        assert (db.get_chat("astra-a-chat") or {}).get("model") == "gpt-6.3-astra"
        assert _task_model("astra-a-task") == "gpt-6.3-astra"
        assert outside_store.get_wrapup("astra-a")["wrapup_model"] == "gpt-6.3-astra"
        assert not _codex_row("gpt-6.2-astra")
        row = _codex_row("gpt-6.3-astra")
        assert row["is_builtin"] is True and row["enabled"] is True and row["tier"] == 1

    def test_6_2_switched_off_before_the_update_leaves_6_3_off(self):
        _before_the_move()
        subscription_store.update_model(_codex_row("gpt-6.2-astra")["id"], enabled=False)
        _first_start()
        row = _codex_row("gpt-6.3-astra")
        assert row["is_builtin"] is True and row["enabled"] is False
        assert not _codex_row("gpt-6.2-astra")

    def test_a_custom_6_2_added_while_the_builtin_exists_keeps_nothing(self):
        # The row is unique per engine and id and the add does nothing on a
        # conflict: it hands back the builtin, which the sync then deletes.
        _before_the_move()
        kept = subscription_store.add_model("codex-cli", "gpt-6.2-astra", "Astra kept",
                                            provider="openai", is_builtin=False)
        assert kept["is_builtin"] is True and kept["display_name"] == "GPT-6.2 Astra"
        assert not subscription_store.custom_model_exists("gpt-6.2-astra")
        agent_store.create_agent("astra-c", "Astra C", execution_path="codex-cli",
                                 default_model="gpt-6.2-astra")
        _first_start()
        assert _pin("astra-c") == "gpt-6.3-astra"
        assert not _codex_row("gpt-6.2-astra")

    def test_a_custom_6_2_added_after_the_update_keeps_its_pins(self):
        from storage import database as db
        _before_the_move()
        _first_start()
        subscription_store.add_model("codex-cli", "gpt-6.2-astra", "GPT-6.2 Astra (kept)",
                                     provider="openai", is_builtin=False)
        agent_store.create_agent("astra-k", "Astra K", execution_path="codex-cli",
                                 default_model="gpt-6.2-astra")
        db.create_chat("astra-k-chat", "u-astra", "astra-k", model="gpt-6.2-astra",
                       execution_path="codex-cli")
        _first_start()   # every later start
        assert _pin("astra-k") == "gpt-6.2-astra"
        assert (db.get_chat("astra-k-chat") or {}).get("model") == "gpt-6.2-astra"
        assert _codex_row("gpt-6.2-astra")["is_builtin"] is False
        assert app_config.live_model_id("gpt-6.2-astra", "codex-cli") == "gpt-6.2-astra"

    def test_a_custom_6_3_made_before_the_update_is_promoted(self):
        # It keeps its own switch; the registry sets its name, prices and tier.
        _before_the_move()
        own = subscription_store.add_model("codex-cli", "gpt-6.3-astra", "My Astra", provider="openai",
                                           is_builtin=False, pricing_input=1.0, pricing_output=2.0, tier=3)
        subscription_store.update_model(own["id"], enabled=False)
        _first_start()
        row = _codex_row("gpt-6.3-astra")
        assert row["id"] == own["id"] and row["is_builtin"] is True and row["enabled"] is False
        assert row["display_name"] == "GPT-6.3 Astra" and row["tier"] == 1
        assert (row["pricing_input"], row["pricing_output"], row["pricing_cache_write"],
                row["pricing_cache_read"]) == pytest.approx((8.0, 40.0, 10.0, 0.40))
        assert not _codex_row("gpt-6.2-astra")


def test_the_two_gpt_6_2_swaps_are_lossless_by_the_registrys_rule():
    """The rule of MODEL_SUCCESSORS for 6.1 Sol and 6 Astra: every price the
    same or lower, the same long-context line, window, flags, engines and
    tier. The retired rows' values as they were on 2026-11-17 (OpenAI's own
    pages): an edit of a new row that breaks the rule fails here."""
    retired = {
        "gpt-6.1-sol": {"pricing": (2.0, 10.0, 2.50, 0.10), "layers": ["codex-cli", "direct-llm"],
                        "server_tools": True, "tier": 2},
        "gpt-6-astra": {"pricing": (10.0, 50.0, 12.50, 1.00), "layers": ["codex-cli"],
                        "server_tools": False, "tier": 1},
    }
    for old_id, old in retired.items():
        new_id = app_config.successor_model(old_id)
        new = app_config.MODEL_REGISTRY[new_id]
        assert old_id not in app_config.MODEL_REGISTRY
        assert all(n <= o for n, o in zip(new["pricing"], old["pricing"], strict=True)), new_id
        assert new["long_context"] == (272_000, 2.0, 1.5) and new["context_window"] == 1_050_000
        assert new["layers"] == old["layers"] and new["tier"] == old["tier"], new_id
        assert new.get("server_tools", False) == old["server_tools"], new_id
        assert new["supports_reasoning"] and new["supports_xhigh"] and new["supports_ultra"], new_id


def test_a_retired_id_is_priced_and_sized_by_its_successor(monkeypatch):
    """A terminal can still run a retired id (Codex's own model menu lists
    it): its usage is priced by its successor's row, never the provider
    default, and an admin's custom row for it still wins."""
    monkeypatch.setattr(subscription_store, "list_models", lambda layer=None: [])
    assert app_config.get_model_pricing("gpt-6.1-sol") == app_config.MODEL_REGISTRY["gpt-6.2-sol"]["pricing"]
    assert app_config.get_model_pricing("gpt-6-astra") == app_config.MODEL_REGISTRY["gpt-6.3-astra"]["pricing"]
    assert app_config.get_model_pricing("gpt-6.2-astra") == app_config.MODEL_REGISTRY["gpt-6.3-astra"]["pricing"]
    assert app_config.get_model_context_window("gpt-6.2-astra") == 1_050_000
    assert app_config.get_model_long_context("gpt-6.2-astra") == (272_000, 2.0, 1.5)
    assert app_config.get_model_long_context("gpt-6.1-sol") == (272_000, 2.0, 1.5)
    assert app_config.get_model_context_window("gpt-6.1-sol") == 1_050_000
    assert app_config.price_usage("gpt-6.1-sol", input_tokens=300_000) == pytest.approx(300_000 * 4.0 / 1_000_000)
    # An id that is neither a row nor retired keeps the provider default.
    assert app_config.get_model_pricing("gpt-5.5", "openai") == app_config.PROVIDER_DEFAULT_PRICING["openai"]
    monkeypatch.setattr(subscription_store, "list_models", lambda layer=None: [
        {"model_id": "gpt-6.1-sol", "pricing_input": 3.0, "pricing_output": 12.0,
         "pricing_cache_write": 0.0, "pricing_cache_read": 0.3, "context_window": 400_000}])
    assert app_config.get_model_pricing("gpt-6.1-sol") == (3.0, 12.0, 0.0, 0.3)
    assert app_config.get_model_context_window("gpt-6.1-sol") == 400_000


def _raw_pin(slug: str, model: str) -> None:
    """A pin written after the boot walk (an old MCP call, a restore): the
    walk runs at boot only, so the row keeps the retired id."""
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE agents SET default_model = %s WHERE slug = %s", (model, slug))
        conn.commit()
    agent_store._invalidate_cache()


class TestLiveModelId:
    def test_a_current_or_unknown_id_is_itself_without_a_lookup(self, monkeypatch):
        def _no_lookup(model_id):
            raise AssertionError("no row lookup for an id that is not retired")
        monkeypatch.setattr(subscription_store, "custom_model_exists", _no_lookup)
        assert app_config.live_model_id("claude-opus-5-5") == "claude-opus-5-5"
        assert app_config.live_model_id("my-custom") == "my-custom"
        assert app_config.live_model_id("") == ""

    def test_a_retired_id_is_its_successor_unless_an_admin_kept_it(self, monkeypatch):
        monkeypatch.setattr(subscription_store, "custom_model_exists", lambda m, layers=(): False)
        assert app_config.live_model_id("claude-opus-4-8[1m]") == "claude-opus-5-5"
        assert app_config.live_model_id("gpt-6-sol") == "gpt-6.2-sol"
        assert app_config.live_model_id("gpt-6.1-sol") == "gpt-6.2-sol"
        assert app_config.live_model_id("gpt-6-astra") == "gpt-6.3-astra"
        assert app_config.live_model_id("gpt-6.2-astra") == "gpt-6.3-astra"
        assert app_config.live_model_id("gpt-6.2-astra", "codex-cli") == "gpt-6.3-astra"
        assert app_config.live_model_id("claude-fable-5-1") == "claude-fable-5-2"
        monkeypatch.setattr(subscription_store, "custom_model_exists",
                            lambda m, layers=(): m == "claude-opus-5")
        assert app_config.live_model_id("claude-opus-5") == "claude-opus-5"
        monkeypatch.setattr(subscription_store, "custom_model_exists",
                            lambda m, layers=(): m == "claude-fable-5-1")
        assert app_config.live_model_id("claude-fable-5-1") == "claude-fable-5-1"

    def test_a_lookup_error_answers_the_successor(self, monkeypatch):
        def _boom(model_id, layers=()):
            raise RuntimeError("db down")
        monkeypatch.setattr(subscription_store, "custom_model_exists", _boom)
        assert app_config.live_model_id("claude-sonnet-5") == "claude-sonnet-5-5"


@pytest.mark.usefixtures("temp_db")
class TestReadTimeSuccession:
    @pytest.fixture(autouse=True)
    def _builtins(self, temp_db):
        # The builtin rows, synced the way boot syncs them: a layer-aware
        # resolution reads them.
        from core.session.session_manager import get_all_capabilities
        for path, caps in get_all_capabilities().items():
            subscription_store.sync_builtin_models(path, caps.get("models", []))

    def test_an_agent_pin_written_after_the_walk_runs_on_its_successor(self):
        agent_store.create_agent("late-a", "Late A", execution_path="claude-code-cli")
        _raw_pin("late-a", "claude-opus-5")
        assert app_config.resolve_agent_model("late-a") == "claude-opus-5-5"

    def test_a_terra_or_qwen_pin_written_after_the_walk_runs_on_its_successor(self):
        agent_store.create_agent("late-t", "Late T", execution_path="codex-cli")
        _raw_pin("late-t", "gpt-5.6-terra")
        assert app_config.resolve_agent_model("late-t") == "gpt-6.1-terra"
        agent_store.create_agent("late-q", "Late Q", execution_path="direct-llm")
        assert app_config.resolve_run_model("late-q", "qwen/qwen3.6-27b") == "qwen/qwen3.8-27b"

    def test_a_sol_pin_without_its_engine_runs_on_the_runs_first_engine(self):
        # GPT-6.2 Sol is on Codex and Direct LLM: a model-only pin takes the
        # run's first engine when it offers the id, else the allowlist's
        # order (engine_for_model), the rule of every two-engine id.
        from services.engines import engine_resolution
        agent_store.create_agent("sol-a", "Sol A", execution_path="claude-code-cli",
                                 execution_paths=["codex-cli", "direct-llm"])
        agent = agent_store.get_agent("sol-a") or {}
        assert engine_resolution.engine_for_model(agent, "gpt-6.2-sol", first="direct-llm") == "direct-llm"
        assert engine_resolution.engine_for_model(agent, "gpt-6.2-sol", first="codex-cli") == "codex-cli"
        assert engine_resolution.engine_for_model(agent, "gpt-6.2-sol", first="claude-code-cli") == "codex-cli"
        assert engine_resolution.engine_for_model(agent, "gpt-6.3-astra", first="direct-llm") == "codex-cli"

    def test_the_pins_read_at_run_time_follow_6_2_astra_to_6_3(self):
        # A check's judge, the title setting, a template's task and a
        # browser's sticky pick are never rewritten: each reads 6.2 Astra as
        # 6.3 through config.live_model_id.
        import asyncio

        from services import title_generator
        from services.checks import documents
        from services.community import template_task_seeder
        from services.community.community_agent_template_store import TaskItem
        from storage import db_settings
        from ws.dashboard_chat_text import live_model
        agent_store.create_agent("late-x", "Late X", execution_path="codex-cli")
        assert documents.judge_envelope_problem("late-x", {"engine": "codex-cli", "model": "gpt-6.2-astra"}) is None
        db_settings.set_platform_setting(title_generator._SETTING_MODEL, "gpt-6.2-astra")
        assert title_generator._pinned_model() == "gpt-6.3-astra"
        item = TaskItem("t", "", "agent", "go", "cron", "0 9 * * *", None, None, "active", False, None,
                        override_model="gpt-6.2-astra", layer="codex-cli")
        assert template_task_seeder._seed_pins(item, "late-x") == ("gpt-6.3-astra", "codex-cli")
        assert asyncio.run(live_model("gpt-6.2-astra", "codex-cli")) == "gpt-6.3-astra"
        # The Codex default stays GPT-6.2 Sol.
        assert app_config.resolve_layer_default_model("codex-cli") == "gpt-6.2-sol"

    def test_a_run_and_its_chat_row_name_the_same_model(self):
        # The runner stamps the chat row (billing reads it) and the config
        # builder starts the session: ONE rule for both.
        agent_store.create_agent("late-b", "Late B", execution_path="codex-cli",
                                 default_model="gpt-6.1-sol")
        assert app_config.resolve_run_model("late-b", "gpt-5.6-luna") == "gpt-6-luna"
        assert app_config.resolve_run_model("late-b", None) == app_config.resolve_run_model(
            "late-b", None, layer="codex-cli")
        # The agent pinned to the retired 6.1 Sol runs on 6.2 Sol.
        assert app_config.resolve_run_model("late-b", "") == "gpt-6.2-sol"
