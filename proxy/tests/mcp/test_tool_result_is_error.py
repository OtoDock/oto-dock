"""Whether a call failed, as Claude Code's hook says it: by its own event for a
failed call or by the result's failure flag, never by a word of the text.

The flag marks the step on the page (``pump_prompts``). What a call costs is
decided by the engine's own answer (``core/events/tool_fees``).
"""

from __future__ import annotations

import importlib.util

import pytest

from tests._paths import PROXY_DIR

_FWD = PROXY_DIR / "hooks" / "tool_result_forwarder.py"
_spec = importlib.util.spec_from_file_location("tool_result_forwarder", _FWD)
forwarder = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(forwarder)

#: Texts of calls that worked and of calls that did not: none of them says which.
WORDS = ["Error generating image: 429 quota exceeded", "error: none found", "saved to terror.mp4",
         "Generated image: preview attached", "", '{"error": "x"}']


class TestIsErrorDerivation:
    @pytest.mark.parametrize("flag", ["is_error", "isError"])
    def test_the_structured_flag(self, flag):
        # The MCP protocol's word is isError; both spellings are read.
        assert forwarder._is_error_result({flag: True, "content": "boom"}) is True
        assert forwarder._is_error_result({flag: False, "content": "Error: boom"}) is False

    @pytest.mark.parametrize("words", WORDS)
    def test_a_word_of_the_text_decides_nothing(self, words):
        for result in ({"content": words}, [{"type": "text", "text": words}], words):
            assert forwarder._is_error_result(result) is False

    @pytest.mark.parametrize("words", WORDS)
    @pytest.mark.parametrize("tool", ["mcp__image-gen__generate_image", "Edit", "WebFetch"])
    def test_the_line_of_a_call_that_worked_never_says_error(self, tool, words):
        assert forwarder._extract_summary(tool, {}, words) == "ok"

    def test_a_flagged_calls_line_is_its_first_line(self):
        assert forwarder._failure_summary("Refused: at most 4.\nmore") == "error: Refused: at most 4."


class TestHookRequestCarriesFlag:
    def test_default_false_and_explicit_true(self):
        from api.hooks.lifecycle import HookToolResultRequest

        default = HookToolResultRequest(session_id="s", tool_name="t", summary="ok")
        assert default.is_error is False

        flagged = HookToolResultRequest(
            session_id="s", tool_name="t", summary="error: boom", is_error=True,
        )
        assert flagged.is_error is True


class TestFailureEvent:
    def test_the_failure_event_is_an_error_whatever_its_summary(self):
        assert forwarder._is_failure({"hook_event_name": "PostToolUseFailure"}) is True
        assert forwarder._is_failure({"hook_event_name": "PostToolUse"}) is False
        assert forwarder._is_failure({}) is False


@pytest.mark.parametrize("words", WORDS)
def test_the_terminals_line_and_codexs_follow_the_flag_too(words):
    from core.session.transcript_tool_events import result_summary
    assert result_summary("mcp__a__b", words) == "ok"
    assert result_summary("mcp__a__b", words, failed=True).startswith("error")
    assert result_summary("Bash", "boom", failed=True) == "error: boom"
