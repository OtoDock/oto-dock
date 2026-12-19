"""A key that answers the terminal's own question about a call is no draft.

While the hook's note says the terminal may ask about a call
(``session_state.terminal_ask_since``), the keys its question takes leave the
box's draft mark alone, so a message waiting in the chat goes in once the
call's result is in, not when the mark lapses. Everything else typed then is
a draft, as the browser sends it: one key per write.
"""
import pytest
import pytest_asyncio

from core import concurrency
from core.session import interactive_session as isess, session_events, session_state
from tests._terminal import close_all, register


@pytest_asyncio.fixture(autouse=True)
async def _clean_registry():
    concurrency.init()
    isess._lock = None
    isess._sessions.clear()
    real_live = concurrency._live_available_mb
    concurrency._live_available_mb = lambda: 32768
    yield
    concurrency._live_available_mb = real_live
    session_state.clear_terminal_asks("s")
    await close_all(reason="test-teardown")
    isess._sessions.clear()
    concurrency._sessions.clear()
    concurrency._session_added_at.clear()


async def _terminal(execution_path: str):
    term = await register(session_id="s", chat_id="chat-keys", agent_name="agent",
                          execution_path=execution_path)
    term._mark_ready()
    return term


def _type(term, keys: bytes) -> None:
    for key in keys:
        term.deliver_dashboard_input(bytes([key]))


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path, key", [
    ("claude-code-cli", b"4"),
    ("codex-cli", b"n"),
    ("codex-cli", b"y"),
])
async def test_a_key_that_answers_the_terminals_question_is_no_draft(execution_path, key):
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(b"\x1b[200~go on\x1b[201~\r", composer=True)
    assert [i["text"] for i in term._prompt_queue] == ["go on"]
    _type(term, key)
    assert not term._composer_dirty
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    assert term.dialog_gate() is None
    assert term._prompt_gates_blocked() != "composer_dirty"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path, draft", [
    ("claude-code-cli", b"hi"),
    ("codex-cli", b"no rush"),
])
async def test_a_message_typed_while_the_note_holds_is_a_draft(execution_path, draft):
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    _type(term, draft[:1])
    # A Codex answer letter alone is the question's; the next key is the draft's.
    assert term._composer_dirty is (execution_path == "claude-code-cli")
    _type(term, draft[1:])
    assert term._composer_dirty
    _type(term, b"\r")
    assert not term._composer_dirty


@pytest.mark.asyncio
async def test_a_key_during_a_judged_call_is_a_draft():
    term = await _terminal("claude-code-cli")
    session_state.note_terminal_ask("s", "toolu_1")
    _type(term, b"4")
    assert not term._composer_dirty
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    # A call the terminal's reviewer judges shows no question: a key is the box's.
    session_state.note_terminal_ask("s", "toolu_2", judged=True)
    _type(term, b"4")
    assert term._composer_dirty


@pytest.mark.asyncio
async def test_an_answer_keeps_a_draft_typed_before_the_question():
    term = await _terminal("claude-code-cli")
    _type(term, b"draft")
    assert term._composer_dirty
    session_state.note_terminal_ask("s", "toolu_1")
    _type(term, b"\r")
    assert term._composer_dirty


_UP, _DOWN = b"\x1b[A", b"\x1b[B"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path", ["claude-code-cli", "codex-cli"])
async def test_an_arrow_while_the_note_holds_is_a_draft(execution_path):
    """The note holds for a call the engine allowed by itself too, where no
    question shows: an arrow there recalls an earlier message into the box,
    and the waiting message must not be typed behind it."""
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(b"\x1b[200~go on\x1b[201~\r", composer=True)
    term.deliver_dashboard_input(_UP)
    assert term._composer_dirty
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    session_state.clear_terminal_asks("s")
    assert term._prompt_gates_blocked() == "composer_dirty"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path", ["claude-code-cli", "codex-cli"])
async def test_arrows_then_enter_in_a_question_leave_no_mark(execution_path):
    """A real question answered by moving its picker: the Enter after the
    arrows puts back the mark they covered, none here, so the waiting
    message goes in."""
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(b"\x1b[200~go on\x1b[201~\r", composer=True)
    for key in (_DOWN, _DOWN, b"\r"):
        term.deliver_dashboard_input(key)
    assert not term._composer_dirty
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    assert term._prompt_gates_blocked() != "composer_dirty"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path", ["claude-code-cli", "codex-cli"])
@pytest.mark.parametrize("moves", [(_DOWN,), (_DOWN, _DOWN), (_UP, _DOWN)])
async def test_a_draft_typed_before_the_question_keeps_its_mark_after_arrows_and_enter(execution_path, moves):
    """A draft in the box, then the terminal asks and the person moves its
    picker and presses Enter: the draft is still in the box, so the Enter
    puts its mark back, as a parked question's Enter does, and the waiting
    message is not typed behind it."""
    term = await _terminal(execution_path)
    _type(term, b"half a thought")
    drafted_at = term._composer_dirty_at
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(b"\x1b[200~go on\x1b[201~\r", composer=True)
    for key in (*moves, b"\r"):
        term.deliver_dashboard_input(key)
    assert (term._composer_dirty, term._composer_dirty_at) == (True, drafted_at)
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    session_state.clear_terminal_asks("s")
    assert term._prompt_gates_blocked() == "composer_dirty"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path, key", [
    ("claude-code-cli", b"2"), ("codex-cli", b"y"), ("codex-cli", b"2"),
])
async def test_a_draft_typed_before_the_question_keeps_its_mark_after_a_one_stroke_answer(execution_path, key):
    term = await _terminal(execution_path)
    _type(term, b"half a thought")
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(b"\x1b[200~go on\x1b[201~\r", composer=True)
    term.deliver_dashboard_input(key)
    session_events.post_tool("s", "Bash", tool_use_id="toolu_1")
    session_state.clear_terminal_asks("s")
    assert term._prompt_gates_blocked() == "composer_dirty"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path", ["claude-code-cli", "codex-cli"])
async def test_text_typed_after_the_moves_is_sent_by_the_enter(execution_path):
    """Only the picker's moves alone answer with the Enter: text typed after
    them is the box's, and the Enter sends it as any typed line."""
    term = await _terminal(execution_path)
    _type(term, b"half a thought")
    session_state.note_terminal_ask("s", "toolu_1")
    term.deliver_dashboard_input(_DOWN)
    _type(term, b"ok")
    term.deliver_dashboard_input(b"\r")
    assert not term._composer_dirty


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path, key", [
    ("claude-code-cli", b"\x1b"), ("claude-code-cli", b"\x03"),
    ("codex-cli", b"\x1b"), ("codex-cli", b"\x03"), ("codex-cli", b"2"),
])
async def test_escape_ctrl_c_and_a_first_digit_answer_in_one_stroke(execution_path, key):
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    _type(term, key)
    assert not term._composer_dirty


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_path, keys, marked_at", [
    ("claude-code-cli", b"2 x", 1),
    ("claude-code-cli", b" ", 0),
    ("claude-code-cli", b"\t", 0),
    ("codex-cli", b"any", 1),
    ("codex-cli", b"yay", 1),
])
async def test_a_key_after_the_first_is_a_draft(execution_path, keys, marked_at):
    """Only the first key since the question answers it: a message that
    starts with a digit, a space or an answer letter is a draft from its
    second key at the latest."""
    term = await _terminal(execution_path)
    session_state.note_terminal_ask("s", "toolu_1")
    for i, key in enumerate(keys):
        _type(term, bytes([key]))
        if i >= marked_at:
            assert term._composer_dirty, (keys, i)
        else:
            assert not term._composer_dirty, (keys, i)


@pytest.mark.asyncio
async def test_a_second_question_in_one_codex_reply_takes_its_own_first_key():
    """Each question starts its own first key: two in one reply answered
    `y` then `n` leave no mark, and a word after the second answer marks."""
    term = await _terminal("codex-cli")
    session_state.note_terminal_ask("s", "call_1")
    _type(term, b"y")
    session_state.note_terminal_ask("s", "call_2")
    _type(term, b"n")
    assert not term._composer_dirty
    _type(term, b"ok")
    assert term._composer_dirty
