"""Tests for the per-tool MCP cost evaluator (`services/mcp/mcp_cost_engine.py`).

The engine is a pure function — no DB, no async — so these tests don't
need the temp_db fixture. They build CostsBlock fixtures inline and call
`evaluate()` directly.
"""

import pytest

from services.mcp import mcp_cost_engine
from services.mcp.mcp_cost_engine import evaluate
from services.mcp.mcp_registry import CostRule, CostsBlock

# ═══════════════════════════════════════════════════════════════════════════
# Fixtures — a rule set shaped like a picture tool's tiers. The prices are made
# up: a real tool's rows are checked against its vendor's page beside the tool
# (tests/mcp/test_image_gen_mcp.py, test_video_gen_mcp.py).
# ═══════════════════════════════════════════════════════════════════════════


def _tiered_costs() -> CostsBlock:
    return CostsBlock(
        currency="USD",
        provider="pictures",
        rules=[
            CostRule(tool="generate_image",
                     match={"model": "model-a", "quality": "high"},
                     amount=0.134, multiply_by="num_images"),
            CostRule(tool="generate_image",
                     match={"model": "model-a"},
                     amount=0.039, multiply_by="num_images"),
            CostRule(tool="generate_image",
                     match={"model": "model-b", "quality": "high"},
                     amount=0.08, multiply_by="num_images"),
            CostRule(tool="generate_image",
                     match={"model": "model-b"},
                     amount=0.04, multiply_by="num_images"),
            CostRule(tool="edit_image_ai",
                     match={"model": "model-b"},
                     amount=0.04),
            CostRule(tool="edit_image_ai",
                     amount=0.039),
        ],
    )


# ═══════════════════════════════════════════════════════════════════════════
# Basic matching
# ═══════════════════════════════════════════════════════════════════════════


class TestEvaluate:
    def test_no_costs_block_returns_none(self):
        assert evaluate("any", "any_tool", {}, None) is None

    def test_no_rules_returns_none(self):
        block = CostsBlock(currency="USD", provider="x", rules=[])
        assert evaluate("any", "any_tool", {}, block) is None

    def test_tool_name_mismatch_returns_none(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="foo", amount=1.0),
        ])
        assert evaluate("any", "bar", {}, block) is None

    def test_catch_all_matches_when_no_match_keys(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="foo", amount=2.5),
        ])
        hit = evaluate("any", "foo", {"unrelated": "yes"}, block)
        assert hit is not None
        assert hit.amount == 2.5
        assert hit.provider == "x"
        assert hit.model == ""
        assert hit.currency == "USD"

    def test_match_subset_required(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="foo", match={"a": 1, "b": 2}, amount=1.0),
        ])
        # Missing key b → no match
        assert evaluate("any", "foo", {"a": 1}, block) is None
        # Wrong value → no match
        assert evaluate("any", "foo", {"a": 1, "b": 3}, block) is None
        # Exact subset → match
        hit = evaluate("any", "foo", {"a": 1, "b": 2, "c": 99}, block)
        assert hit is not None and hit.amount == 1.0


# ═══════════════════════════════════════════════════════════════════════════
# First-match-wins ordering
# ═══════════════════════════════════════════════════════════════════════════


class TestFirstMatchWins:
    @pytest.fixture
    def block(self):
        return _tiered_costs()

    def test_model_a_high(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-a", "quality": "high"}, block)
        assert hit is not None
        assert hit.amount == 0.134
        assert hit.model == "model-a"

    def test_model_a_standard_via_catch_all(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-a", "quality": "standard"}, block)
        assert hit is not None
        assert hit.amount == 0.039
        assert hit.model == "model-a"

    def test_model_a_no_quality_arg_falls_through(self, block):
        # LLM omitted quality — relies on the catch-all rule (which is the
        # documented author convention).
        hit = evaluate("pictures", "generate_image", {"model": "model-a"}, block)
        assert hit is not None
        assert hit.amount == 0.039

    def test_model_b_high(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-b", "quality": "high"}, block)
        assert hit is not None
        assert hit.amount == 0.08
        assert hit.model == "model-b"

    def test_model_b_standard(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-b", "quality": "standard"}, block)
        assert hit is not None
        assert hit.amount == 0.04

    def test_edit_model_b(self, block):
        hit = evaluate("pictures", "edit_image_ai", {"model": "model-b"}, block)
        assert hit is not None
        assert hit.amount == 0.04
        assert hit.model == "model-b"

    def test_edit_no_model_falls_to_default(self, block):
        # LLM omitted model — catches the trailing catch-all.
        hit = evaluate("pictures", "edit_image_ai", {}, block)
        assert hit is not None
        assert hit.amount == 0.039
        assert hit.model == ""


# ═══════════════════════════════════════════════════════════════════════════
# multiply_by
# ═══════════════════════════════════════════════════════════════════════════


class TestMultiplyBy:
    @pytest.fixture
    def block(self):
        return _tiered_costs()

    def test_three_images(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-a", "num_images": 3}, block)
        assert hit is not None
        assert hit.amount == pytest.approx(0.039 * 3)

    def test_missing_arg_defaults_to_one(self, block):
        # `num_images` omitted — multiplier falls back to 1, not 0 and not match-failure.
        hit = evaluate("pictures", "generate_image", {"model": "model-a"}, block)
        assert hit is not None
        assert hit.amount == 0.039

    def test_garbage_arg_falls_back_to_one(self, block):
        # Hostile/buggy input — should not raise, should not zero out.
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-a", "num_images": "not-an-int"}, block)
        assert hit is not None
        assert hit.amount == 0.039

    def test_zero_or_negative_clamped_to_one(self, block):
        hit = evaluate("pictures", "generate_image",
                       {"model": "model-a", "num_images": 0}, block)
        assert hit is not None
        assert hit.amount == 0.039


class TestMultiplyMax:
    """The smaller of the argument and the row's maximum multiplies, and no
    number a model sends makes a call that worked free or endless."""

    @staticmethod
    def _amount(given, most=0, **kw) -> float:
        block = CostsBlock(currency="USD", provider="p", rules=[
            CostRule(tool="t", amount=2.0, multiply_by="n", multiply_max=most, **kw)])
        return evaluate("m", "t", {"n": given, "pics": ["a"] * 3}, block).amount

    @pytest.mark.parametrize("given, counted", [
        (1, 1), (3, 3), (4, 4), (5, 4), (1_000_000, 4), ("9", 4), ("3", 3), (3.9, 3), (99.9, 4), (0, 1), (-7, 1),
        ("many", 1), (None, 1), ([4], 1), (True, 1), (float("nan"), 1),
    ])
    def test_the_smaller_of_the_two_counts(self, given, counted):
        assert self._amount(given, 4) == 2.0 * counted

    @pytest.mark.parametrize("given, counted", [
        ("4.0", 4), ("2.9", 2), (" 3 ", 3), ("1e1", 10), ("0.4", 1), ("-7.5", 1), ("7", 7), ("1_0", 10), ("many", 1),
        ("4.0 pictures", 1), ("", 1), ("nan", 1), ("true", 1), ("0" * 5000 + "7", 7), ("0" * 5000 + "7.5", 7),
    ])
    def test_a_text_is_the_number_it_writes(self, given, counted):
        """As ``extra`` reads it (``_count``), and then as a number is read."""
        assert self._amount(given) == 2.0 * counted
        assert self._amount(given, 4) == 2.0 * min(counted, 4)

    @pytest.mark.parametrize("given", [float("inf"), 10 ** 400, "9" * 400, "0" * 600 + "9" * 400, 10 ** 308,
                                       "inf", "1e400", "1e30", "9" * 5000])
    def test_a_number_nobody_can_multiply_by_is_the_maximum(self, given):
        assert self._amount(given, 4) == 8.0

    @pytest.mark.parametrize("given", [float("-inf"), -(10 ** 400), "-" + "9" * 400, "-inf", "-1e400", "-" + "9" * 5000])
    def test_a_number_below_every_number_is_one(self, given):
        assert self._amount(given, 4) == 2.0 and self._amount(given) == 2.0

    @pytest.mark.parametrize("given, counted", [
        (999, 999), (1000, 1000), (1001, 1000), (1_000_000, 1000), ("1e6", 1000), (float("inf"), 1000), (10 ** 400, 1000),
        ("9" * 5000, 1000), (0, 1), (-3, 1), ("many", 1),
    ])
    def test_a_row_that_names_none_counts_a_thousand_at_most(self, given, counted):
        """The default is one value, for an admin's own tool."""
        assert mcp_cost_engine.DEFAULT_MULTIPLY_MAX == 1000
        assert self._amount(given) == 2.0 * counted

    def test_a_row_may_name_more_or_less_than_the_default(self):
        assert self._amount(1_000_000, 5000) == 10_000.0 and self._amount(9, 4) == 8.0

    def test_a_price_past_every_number_counts_once(self, caplog):
        assert self._amount(10 ** 308, 10 ** 308, extra={"pics": 0.5}) == 2.0
        assert "past every number" in caplog.text


class TestTheMostOfAnExtra:
    """A row's ``multiply_max``, or the default, bounds each count of
    ``extra`` as it bounds ``multiply_by``, and no count makes a call free."""

    @staticmethod
    def _amount(given, most=0, amount=0.0, price=0.5, **more) -> float:
        block = CostsBlock(currency="USD", provider="p", rules=[
            CostRule(tool="t", amount=amount, multiply_max=most, extra={"n": price, **more})])
        return evaluate("m", "t", {"n": given, "pics": ["a"] * 9}, block).amount

    @pytest.mark.parametrize("given, counted", [
        (3, 3), (4, 4), (4.1, 4), (1_000_000, 4), ("9", 4), ("2.5", 3), (["a"] * 3, 3), (["a"] * 5000, 4), (0, 0), (-7, 0),
        (0.2, 1), ("many", 0), (None, 0), ({"a": 1}, 0), (True, 0),
    ])
    def test_the_smaller_of_the_two_counts(self, given, counted):
        assert self._amount(given, 4) == 0.5 * counted

    @pytest.mark.parametrize("given", [float("inf"), 10 ** 400, "9" * 400, "9" * 5000, "inf", "1e400", 1e308, 10 ** 308])
    def test_a_number_nobody_can_count_is_the_maximum(self, given):
        assert self._amount(given, 4) == 2.0

    @pytest.mark.parametrize("given, counted", [
        (999, 999), (1000, 1000), (1000.2, 1000), (1_000_000, 1000), ("1e6", 1000), (["a"] * 5000, 1000),
        (float("inf"), 1000), (10 ** 400, 1000), ("9" * 5000, 1000), (0, 0), (-3, 0), ("many", 0),
    ])
    def test_a_row_that_names_none_counts_a_thousand_at_most(self, given, counted):
        assert self._amount(given) == 0.5 * counted

    @pytest.mark.parametrize("given", [True, False, 0, -3, -0.5, "many", "", {"a": 1}, {}, None])
    def test_a_value_that_is_there_and_is_no_count_adds_nothing(self, given):
        """So a row priced by ``extra`` alone counts nothing for it."""
        block = CostsBlock(currency="USD", provider="p", rules=[
            CostRule(tool="t", match={"n": {"present": True}}, amount=0.0, extra={"n": 0.5}),
            CostRule(tool="t", amount=9.0)])
        hit = evaluate("m", "t", {"n": given}, block)
        assert hit.amount == (0.0 if given not in (None, "", {}) else 9.0)

    @pytest.mark.parametrize("given", [float("nan"), "nan"])
    def test_no_number_counts_once_and_says_so(self, given, caplog):
        assert self._amount(given) == 0.5 and self._amount(given, 4) == 0.5
        assert "no number that counts" in caplog.text

    @pytest.mark.parametrize("given", [float("-inf"), -(10 ** 400), "-" + "9" * 5000, "-inf"])
    def test_a_number_below_every_number_is_none(self, given):
        assert self._amount(given, 4) == 0 and self._amount(given) == 0

    def test_a_row_may_name_more_or_less_than_the_default(self):
        assert self._amount(1_000_000, 5000) == 2500.0 and self._amount(9, 4) == 2.0

    def test_each_number_of_a_row_has_the_rows_most(self):
        block = CostsBlock(currency="USD", provider="p", rules=[
            CostRule(tool="t", amount=2.0, multiply_by="n", multiply_max=4, extra={"pics": 0.5, "clips": 0.25})])
        hit = evaluate("m", "t", {"n": 9, "pics": ["a"] * 7, "clips": 3}, block)
        assert hit.amount == 2.0 * 4 + 0.5 * 4 + 0.25 * 3

    @pytest.mark.parametrize("amount, price, more, counted", [
        (0.0, 5.0, {}, 5.0), (0.0, 5.0, {"pics": 7.0}, 7.0), (0.0, 5.0, {"gone": 7.0}, 5.0), (9.0, 5.0, {"pics": 7.0}, 9.0),
        (1e308, 1e308, {"pics": 1e308}, 1e308),
    ])
    def test_a_price_past_every_number_is_the_dearest_once(self, amount, price, more, counted, caplog):
        """A row priced by ``extra`` alone has an ``amount`` of 0: that was the
        price of such a call. The dearest the call has is always a number."""
        assert self._amount(1e308, 10 ** 308, amount=amount, price=price, **more) == counted
        assert "past every number" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    def test_tool_input_none_returns_none_not_catch_all(self):
        """If TOOL_INPUT didn't arrive, we MUST NOT silently match a catch-all
        rule — that would charge for a tool whose args we never observed.
        """
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="generate_image", amount=10.0),  # catch-all
        ])
        assert evaluate("pictures", "generate_image", None, block) is None

    def test_wildcard_tool_matches_any(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="*", amount=0.5),
        ])
        hit = evaluate("any", "anything_at_all", {}, block)
        assert hit is not None
        assert hit.amount == 0.5

    def test_rounded_to_six_decimals(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="foo", amount=0.001, multiply_by="n"),
        ])
        hit = evaluate("any", "foo", {"n": 1}, block)
        assert hit is not None
        # 0.001 * 1 = 0.001 exactly
        assert hit.amount == 0.001


# ═══════════════════════════════════════════════════════════════════════════
# List-valued match (framework feature): one rule covers several arg values
# sharing a price tier. Generic — not image-gen-specific.
# ═══════════════════════════════════════════════════════════════════════════


class TestListMatch:
    def _block(self) -> CostsBlock:
        # Most specific first (first-match-wins).
        return CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="gen", match={"q": "high", "ratio": ["16:9", "9:16"]}, amount=0.25),
            CostRule(tool="gen", match={"q": "high"}, amount=0.167),
            CostRule(tool="gen", match={"ratio": ["16:9", "9:16"]}, amount=0.063),
            CostRule(tool="gen", amount=0.042),
        ])

    def test_membership_hits_the_tier(self):
        assert evaluate("m", "gen", {"q": "high", "ratio": "16:9"}, self._block()).amount == 0.25

    def test_value_outside_list_falls_through(self):
        # "1:1" not in the list → next matching rule (high, no ratio) wins.
        assert evaluate("m", "gen", {"q": "high", "ratio": "1:1"}, self._block()).amount == 0.167

    def test_absent_key_never_matches_a_list(self):
        # ratio omitted → the list rule can't match → square default tier.
        assert evaluate("m", "gen", {"q": "high"}, self._block()).amount == 0.167

    def test_list_rule_without_other_constraints(self):
        assert evaluate("m", "gen", {"ratio": "9:16"}, self._block()).amount == 0.063

    def test_default_when_no_rule_matches(self):
        assert evaluate("m", "gen", {"ratio": "1:1"}, self._block()).amount == 0.042

    def test_scalar_match_is_the_same_value(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="t", match={"k": "v"}, amount=1.0),
        ])
        assert evaluate("m", "t", {"k": "v"}, block).amount == 1.0
        assert evaluate("m", "t", {"k": "other"}, block) is None


# ═══════════════════════════════════════════════════════════════════════════
# A name as the tools read it: a tool takes a near spelling of an enum member
# as that member (mcps/_shared/tool_args.py), so its price is that member's.
# ═══════════════════════════════════════════════════════════════════════════


class TestFold:
    def _block(self) -> CostsBlock:
        return CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="gen", match={"model": "nano-banana-2.1"}, amount=0.0336),
            CostRule(tool="gen", match={"model": "gpt-image", "ratio": ["16:9", "9:16"]}, amount=0.034),
            CostRule(tool="gen", amount=0.134),
        ])

    @pytest.mark.parametrize("spelling", [
        "nano-banana-2.1", "Nano Banana 2.1", "NANO_BANANA_2.1", " nano-banana-2.1 ", "Nano-Banana-2.1",
    ])
    def test_a_near_spelling_costs_its_own_price(self, spelling):
        hit = evaluate("m", "gen", {"model": spelling}, self._block())
        assert hit is not None and hit.amount == 0.0336 and hit.model == "nano-banana-2.1"

    def test_a_list_member_is_read_the_same_way(self):
        assert evaluate("m", "gen", {"model": "GPT Image", "ratio": "16:9"}, self._block()).amount == 0.034

    def test_another_name_still_falls_through(self):
        assert evaluate("m", "gen", {"model": "nano-banana-2"}, self._block()).amount == 0.134

    def test_a_value_that_is_no_string_is_compared_as_it_is(self):
        block = CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="t", match={"n": 1}, amount=1.0),
        ])
        assert evaluate("m", "t", {"n": 1}, block).amount == 1.0
        assert evaluate("m", "t", {"n": "1"}, block) is None

    def test_the_fold_is_the_tools_own(self):
        """The engine's fold and the tools' (``mcps/_shared/tool_args.py``,
        a twin the release gate holds to the same shape) answer alike."""
        import importlib.util

        from services.mcp import mcp_cost_engine
        from tests._paths import REPO_ROOT

        spec = importlib.util.spec_from_file_location(
            "shared_tool_args_for_fold", REPO_ROOT / "mcps" / "_shared" / "tool_args.py")
        tool_args = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool_args)
        for text in ("Nano Banana 2.1", "gpt-image", "  HIGH ", "a b-c_d", "Ελληνικά-Λέξη", ""):
            assert mcp_cost_engine._fold(text) == tool_args._fold(text)


# ═══════════════════════════════════════════════════════════════════════════
# result_has: a default that hangs on a credential. The arguments cannot say
# which model ran, so the tool's answer does.
# ═══════════════════════════════════════════════════════════════════════════


class TestResultHas:
    def _block(self) -> CostsBlock:
        return CostsBlock(currency="USD", provider="x", rules=[
            CostRule(tool="t", match={"model": "b"}, amount=0.07, multiply_by="n"),
            CostRule(tool="t", amount=0.07, multiply_by="n", result_has="with B."),
            CostRule(tool="t", amount=0.18, multiply_by="n"),
        ])

    def test_the_answer_picks_the_rule(self):
        hit = evaluate("m", "t", {"n": 5}, self._block(), tool_result="Made 5s with B.")
        assert hit.amount == pytest.approx(0.35)

    def test_another_answer_falls_through(self):
        hit = evaluate("m", "t", {"n": 5}, self._block(), tool_result="Made 5s with A.")
        assert hit.amount == pytest.approx(0.9)

    def test_an_unknown_answer_never_matches_it(self):
        assert evaluate("m", "t", {"n": 5}, self._block()).amount == pytest.approx(0.9)
        assert evaluate("m", "t", {"n": 5}, self._block(), tool_result=None).amount == pytest.approx(0.9)

    def test_words_past_the_first_sentence_do_not_count(self):
        # A save path the caller chose sits after the first sentence: its words
        # never price the call.
        answer = "Made 5s with A. Saved to: /work/made with B./clip.mp4"
        assert evaluate("m", "t", {"n": 5}, self._block(), tool_result=answer).amount == pytest.approx(0.9)

    def test_the_arguments_still_come_first(self):
        hit = evaluate("m", "t", {"model": "b", "n": 2}, self._block(), tool_result="Made 2s with A.")
        assert hit.amount == pytest.approx(0.14)


# ═══════════════════════════════════════════════════════════════════════════
# {"present": true} and extra: a price from what a call sends in. A video made
# from a reference clip is billed for the clip's seconds too, at a lower rate,
# and a picture edit for each picture sent with it.
# ═══════════════════════════════════════════════════════════════════════════


class TestPresentAndExtra:
    def _block(self) -> CostsBlock:
        return CostsBlock(currency="USD", provider="video", rules=[
            CostRule(tool="make", match={"clips": {"present": True}}, amount=0.28,
                     multiply_by="seconds", extra={"clip_seconds": 0.28}),
            CostRule(tool="make", amount=0.47, multiply_by="seconds"),
            CostRule(tool="edit", amount=0.03, extra={"pictures": 0.002}),
        ])

    @pytest.mark.parametrize("given", [["a.mp4"], "a.mp4", 0, False])
    def test_a_given_value_is_present(self, given):
        hit = evaluate("m", "make", {"clips": given, "seconds": 10, "clip_seconds": 10}, self._block())
        assert hit.amount == pytest.approx(5.6)

    @pytest.mark.parametrize("given", [None, "", [], {}])
    def test_an_empty_value_is_not_present(self, given):
        hit = evaluate("m", "make", {"clips": given, "seconds": 10, "clip_seconds": 10}, self._block())
        assert hit.amount == pytest.approx(4.7)

    def test_an_absent_value_is_not_present(self):
        assert evaluate("m", "make", {"seconds": 10}, self._block()).amount == pytest.approx(4.7)

    @pytest.mark.parametrize("count, charged", [
        (12, 0.28 * 12), ("12", 0.28 * 12), (11.2, 0.28 * 12), (" 7 ", 0.28 * 7),
        (-4, 0.0), (True, 0.0), ("twelve", 0.0), (None, 0.0), ({"n": 3}, 0.0), (float("inf"), 280.0),
        (float("nan"), 0.28), (10 ** 400, 280.0), ("9" * 400, 280.0), (-(10 ** 400), 0.0),
    ])
    def test_extra_counts_a_number_rounded_up(self, count, charged):
        hit = evaluate("m", "make", {"clips": ["a"], "seconds": 1, "clip_seconds": count}, self._block())
        assert hit.amount == pytest.approx(0.28 + charged)

    def test_extra_counts_a_lists_length(self):
        hit = evaluate("m", "edit", {"pictures": ["a.png", "b.png", "c.png"]}, self._block())
        assert hit.amount == pytest.approx(0.036)

    def test_extra_adds_nothing_for_an_absent_argument(self):
        assert evaluate("m", "edit", {}, self._block()).amount == pytest.approx(0.03)

    @pytest.mark.parametrize("count, counted", [("twelve", 0), (float("nan"), 1)])
    def test_what_nobody_can_count_is_said(self, count, counted, caplog):
        hit = evaluate("m", "make", {"clips": ["a"], "seconds": 1, "clip_seconds": count}, self._block())
        assert hit.amount == pytest.approx(0.28 + 0.28 * counted) and "no number that counts" in caplog.text

    def test_extra_is_added_once_beside_a_multiplier(self):
        """``amount × multiplier + Σ extra``: the multiplier never multiplies an extra."""
        hit = evaluate("m", "make", {"clips": ["a"], "seconds": 10, "clip_seconds": 7}, self._block())
        assert hit.amount == pytest.approx(0.28 * 10 + 0.28 * 7)
        block = CostsBlock(currency="USD", provider="p", rules=[
            CostRule(tool="t", amount=2.0, multiply_by="n", extra={"a": 0.5, "b": 0.25})])
        hit = evaluate("m", "t", {"n": 3, "a": 4, "b": ["x", "y"]}, block)
        assert hit.amount == pytest.approx(2.0 * 3 + 0.5 * 4 + 0.25 * 2)

    def test_the_multiplier_keeps_its_floor_beside_extra(self):
        hit = evaluate("m", "make", {"clips": ["a"], "seconds": 0, "clip_seconds": 3}, self._block())
        assert hit.amount == pytest.approx(0.28 + 0.84)


def test_a_handed_on_answer_has_no_price():
    """A call that hands its work to a job is counted by the job when its
    work arrives, never by this answer (services/tool_jobs); a priced answer
    that only mentions the words keeps its price."""
    from services.tool_jobs.jobs import HANDED_ON
    costs = _tiered_costs()
    args = {"model": "model-a", "num_images": 1}
    priced = evaluate("image-gen-mcp", "generate_image", args, costs, tool_result="Saved")
    assert priced is not None
    assert evaluate("image-gen-mcp", "generate_image", args, costs,
                    tool_result=f"{HANDED_ON}\nThe clip comes to this chat.") is None
    assert evaluate("image-gen-mcp", "generate_image", args, costs,
                    tool_result=f"Saved.\n{HANDED_ON}") is not None
