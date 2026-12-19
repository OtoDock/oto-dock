"""What a delegated lane's result carries back to its caller: the worker's
report, its answers and what a person typed, with one line in place of its
working messages (``lanes._collect_lane_output_since``,
``delivery.finish_report``).

Run: cd proxy && venv/bin/python -m pytest tests/tasks/test_lane_report.py -q
"""

from __future__ import annotations

import asyncio
import time

import pytest

from api.tasks.delegation import _callback_prompt
from core.events import stream_pump
from core.events.common_events import (
    DONE,
    PRODUCER_DONE,
    TEXT,
    TOOL_RESULT,
    TOOL_USE,
    CommonEvent,
    note_mark,
)
from core.layers.cli.layer import cli_chunk_to_events
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.session.transcript_tool_events import NOTE_ROW
from services.scheduler import delivery, lanes
from services.scheduler.scheduler import TaskDefinition
from storage import database as task_store
from tests._paths import REPO_ROOT
from tests._timing import bound
from tests.tasks._run_rows import owed_result

LANE = "lane-chat"
LINE = "Blocked on: nothing"
REPORT = f"The report.\n{LINE}"
# A report of one short paragraph, which the page folds where a tool call follows it.
SHORT_REPORT = ("I ran all twelve rows and they pass. The two that failed this morning were the test's own fault, "
                "not the code's. The branch is at its tip, nothing was pushed, and the file is in your folder.")
LONG_CLOSING = f"{SHORT_REPORT} And once more, at length. {SHORT_REPORT}"
Row = tuple[str, str, str, str]


@pytest.fixture
def lane(temp_db):
    task_store.create_chat(LANE, "user-1", "pa")
    return LANE


def said(text: str) -> Row:
    """An answer of the lane."""
    return ("assistant", text, "", "")


def working(text: str) -> Row:
    """A working message: its engine marked it as a progress note."""
    return ("assistant", text, "", NOTE_ROW)


def person(text: str) -> Row:
    return ("user", text, "", "")


def steer(text: str) -> Row:
    """A follow-up of the delegating agent, the platform's row."""
    return ("user", text, "", '{"agent_slug": "boss", "badge": "delegated by"}')


def event(kind: str = "tool") -> Row:
    return ("event", "", kind, '{"name": "Read"}')


def write(*rows: Row) -> int:
    """The rows on the lane's chat, in order; the last one's id."""
    return int(task_store.add_chat_messages_batch(LANE, list(rows)))


def typed(text: str) -> str:
    """A person's message as the result shows it."""
    return f"[User interjected]: {text}"


def brings(*rows: Row, finished: bool = True) -> tuple[list[str], int]:
    """What a lane that wrote ``rows`` (one paragraph each) brings: its
    messages, and how many it leaves out."""
    write(*rows)
    lane = lanes._collect_lane_output_since(LANE, report_only=True, finished=finished)
    return lane.text.split("\n\n"), lane.left_out


class TestTheRound:
    def test_a_long_rounds_first_messages_are_read_too(self, lane):
        write(person("use the new API"), *[r for _ in range(300) for r in (working("next"), event())], said("Done."))
        whole = lanes._collect_lane_output_since(lane)
        assert whole.text.startswith(f"{typed('use the new API')}\n\nnext\n\n")
        assert whole.text.count("next") == 300 and whole.text.endswith("\n\nDone.")
        assert whole.left_out == 0
        report = lanes._collect_lane_output_since(lane, report_only=True)
        assert report.text == f"{typed('use the new API')}\n\nnext\n\nnext\n\nDone."
        assert report.left_out == 298

    def test_a_continued_lane_brings_its_own_round_alone(self, lane):
        first = write(said("The first round."))
        own = write(person("go on"))
        second = write(working("Reading."), event(), said("The second round."))
        write(person("a third round"), said("The third round."))
        assert lanes._collect_lane_output_since(
            lane, first, own, "go on", second, report_only=True) == ("The second round.", 1)

    def test_a_blank_row_is_no_message(self, lane):
        assert brings(working("Reading."), event(), said("\n\n"), event(), said("Done, all of it.")) == (
            ["Done, all of it."], 1)


class TestTheReport:
    def test_the_working_messages_stay_in_the_lane(self, lane):
        steps = [r for i in range(40) for r in (working(f"Step {i:02}."), event())]
        assert brings(*steps, said(REPORT)) == ([REPORT], 40)

    def test_an_aside_after_the_report_comes_with_it(self, lane):
        aside = f"A helper said the same.\n{LINE}"
        assert brings(working("Reading."), said(REPORT), working("One more look."), event(), said(aside)) == (
            [REPORT, "One more look.", aside], 1)

    def test_with_no_line_a_later_answer_never_hides_the_report(self, lane):
        # The platform asks for a look at a command that ended, and the lane
        # has nothing to add.
        assert brings(working("Reading."), event(), said("The report, with no line."), event("bg_nudge"),
                      working("A look."), event(), said("Already covered.")) == (
            ["The report, with no line.", "Already covered."], 2)

    def test_a_message_queued_after_the_report_never_hides_it(self, lane):
        assert brings(working("Reading."), event(), said("The report, with no line."), person("rename it too"),
                      event(), said("Renamed.")) == (
            ["The report, with no line.", typed("rename it too"), "Renamed."], 1)

    @pytest.mark.parametrize("between", [[steer("also the docs")], [event("metadata"), event("bg_nudge")],
                                         [steer("also the docs"), event("bg_command_spawn")]])
    def test_a_report_cut_in_two_rows_comes_whole(self, lane, between):
        assert brings(working("Reading."), event(), said("The first half"), *between, said(REPORT)) == (
            ["The first half", REPORT], 1)

    @pytest.mark.parametrize("closing", ["Attached.", f"Attached.\n{LINE}", LINE])
    def test_a_report_written_before_a_closing_tool_call_comes_too(self, lane, closing):
        long = "The report, which is much longer than the words that close it."
        assert brings(working("Reading."), event(), working(long), event(), said(closing)) == ([long, closing], 1)

    @pytest.mark.parametrize("closing", ["Done, and posted.", f"Done.\n{LINE}"])
    def test_a_report_comes_however_many_steps_follow_it(self, lane, closing):
        assert brings(working("Reading."), event(), working(SHORT_REPORT), event(), working("The Notebook."),
                      event(), working("The note."), event(), said(closing)) == ([SHORT_REPORT, closing], 3)

    def test_a_report_shorter_than_an_earlier_working_message_comes(self, lane):
        earlier = "I read the twelve files of the folder first, and then the three tests that hold them."
        assert brings(working(earlier), event(), working("All twelve rows pass, nothing pushed."), event(),
                      said("Done.")) == ([earlier, "All twelve rows pass, nothing pushed.", "Done."], 0)

    def test_a_report_of_a_lane_that_ends_on_a_tool_call_comes(self, lane):
        assert brings(working("Reading."), event(), working(SHORT_REPORT), event(),
                      working("Posting the Notebook line."), event()) == (
            [SHORT_REPORT, "Posting the Notebook line."], 1)

    def test_a_report_before_a_line_that_stands_before_a_tool_call_comes_too(self, lane):
        assert brings(working("Reading."), event(), working(SHORT_REPORT), event(), working("One more look."), event(),
                      working(LINE), event(), said(LONG_CLOSING)) == ([SHORT_REPORT, LINE, LONG_CLOSING], 2)

    def test_an_answer_is_compared_with_the_messages_since_the_one_before_it(self, lane):
        first = "The first answer, which is longer than the working message before it."
        assert brings(working("A longer working sentence."), event(), said(first), working("Look."), event(),
                      said("Done.")) == ([first, "Done."], 2)

    def test_a_report_in_two_messages_comes_whole(self, lane):
        part = "What I did, first.\n\nWhat I did, second."
        rest = f"What I produced, which takes more words than the two lines above it.\n{LINE}"
        assert brings(working("Reading."), event(), working(part), event(), said(rest)) == ([*part.split("\n\n"), rest], 1)

    @pytest.mark.parametrize("text", ["x" * (lanes.ASIDE_MAX_CHARS + 1), "One.\n\nTwo."],
                             ids=["long", "two paragraphs"])
    def test_a_message_the_page_shows_as_one_comes_back(self, lane, text):
        assert brings(working("Reading."), event(), working(text), event(), working("Writing."), event(),
                      said(LONG_CLOSING)) == ([*text.split("\n\n"), LONG_CLOSING], 2)

    @pytest.mark.parametrize("text", ["x" * lanes.ASIDE_MAX_CHARS, f"\n\n{'x' * lanes.ASIDE_MAX_CHARS}\n\n",
                                      "One.\nTwo."], ids=["as long", "blank lines around it", "two lines"])
    def test_a_message_the_page_folds_stays(self, lane, text):
        assert brings(working("Reading."), event(), working(text), event(), working("Writing."), event(),
                      said(LONG_CLOSING)) == ([LONG_CLOSING], 3)

    def test_the_page_and_the_result_fold_by_one_rule(self):
        page = (REPO_ROOT / "dashboard" / "src" / "lib" / "activityGroups.ts").read_text(encoding="utf-8")
        part_ways = "the page's noteAsides and the server's lanes._aside are one rule: change both"
        assert f"const ASIDE_MAX_CHARS = {lanes.ASIDE_MAX_CHARS}\n" in page, part_ways
        assert "const text = b.content.trim()\n" in page, part_ways
        assert "if (text.length > ASIDE_MAX_CHARS || text.includes('\\n\\n')) return\n" in page, part_ways

    def test_a_working_message_shorter_than_the_answer_stays(self, lane):
        assert brings(working("I write it."), event(), said("The whole report of the lane.")) == (
            ["The whole report of the lane."], 1)

    def test_a_longer_working_message_before_another_stays(self, lane):
        closing = "The closing words, which are the longest of all."
        assert brings(working("A longer working sentence."), event(), working("Short."), event(), said(closing)) == (
            [closing], 2)

    def test_a_persons_longer_message_never_hides_the_report(self, lane):
        asked = "And what of the docs, which the report does not name at all?"
        assert brings(working("The report, with no line."), event(), person(asked), said("Done.")) == (
            ["The report, with no line.", typed(asked), "Done."], 0)

    def test_a_check_that_sends_the_lane_back_keeps_the_first_report(self, lane):
        assert brings(working("Reading."), event(), said(REPORT), event("check_verdict"), working("The finding."),
                      event(), said(f"Fixed.\n{LINE}")) == ([REPORT, "The finding.", f"Fixed.\n{LINE}"], 1)

    def test_a_completed_lanes_last_message_always_comes(self, lane):
        assert brings(working("Reading."), event(), working("Writing."), event()) == (["Writing."], 1)

    def test_a_row_with_another_mark_is_an_answer(self, lane):
        # A meeting's speaker: the row names the agent, and is no note.
        speaker = ("assistant", "What I think.", "", '{"agent_slug": "pa", "badge": "meeting"}')
        assert brings(working("Reading."), event(), speaker, event(), said("What we agreed.")) == (
            ["What I think.", "What we agreed."], 1)

    def test_a_meetings_turns_come_as_long_notes_do(self, lane):
        # A speaker writes before its closing tool call, so its turn is marked.
        def turn(text: str) -> Row:
            return ("assistant", text, "", '{"note": true, "agent_slug": "pa", "badge": "meeting"}')
        assert brings(turn("We wait.\n\nThe tests are not done."), event(), turn("Agreed."), event(),
                      turn("We meet again on Monday."), event()) == (
            ["We wait.", "The tests are not done.", "We meet again on Monday."], 1)

    def test_two_rows_of_one_message_are_left_out_as_one(self, lane):
        assert brings(working("A summary."), working("Reading."), event(), working("Writing."), event(),
                      said(REPORT)) == ([REPORT], 2)

    def test_a_lane_that_marks_nothing_brings_every_message(self, lane):
        rows = [said("Reading."), event(), said("Writing."), event(), said(REPORT)]
        assert brings(*rows) == (["Reading.", "Writing.", REPORT], 0)


class TestAPerson:
    def test_their_message_comes_with_the_lanes_reply(self, lane):
        assert brings(working("One."), event(), working("Two."), event(), person("skip the docs"),
                      working("The rest of three."), event(), working("I skip them."), event(),
                      working("Four."), event(), said(REPORT)) == (
            [typed("skip the docs"), "The rest of three.", "I skip them.", REPORT], 3)

    def test_a_reply_of_two_rows_is_one_message(self, lane):
        # A summary and then words, before one tool call.
        assert brings(working("One."), person("skip the docs"), working("The rest of one."), event(),
                      working("A summary."), working("I skip them."), event(), working("Two."), event(),
                      said(REPORT)) == (
            [typed("skip the docs"), "The rest of one.", "A summary.", "I skip them.", REPORT], 2)

    def test_each_message_has_its_own_reply(self, lane):
        assert brings(working("One."), person("first"), working("To the first."), event(), working("Two."),
                      event(), working("Three."), person("second"), working("To the second."), event(),
                      working("Four."), event(), working("Five."), event(), said(REPORT)) == (
            [typed("first"), "To the first.", "Two.", typed("second"), "To the second.", "Four.", REPORT], 3)

    def test_a_message_after_the_lanes_last_one_comes(self, lane):
        assert brings(working("One."), event(), working("Two."), person("stop, do it another way"),
                      finished=False)[0][-1] == typed("stop, do it another way")

    def test_their_own_line_starts_no_report(self, lane):
        assert brings(working("One."), person("Wait.\nBlocked on: me"), working("Two."), event(), working("Three."),
                      event(), working("Four."), event(), said("Done.")) == (
            [typed("Wait.\nBlocked on: me"), "Two.", "Three.", "Done."], 2)

    def test_the_platforms_row_is_neither_theirs_nor_a_line(self, lane):
        assert brings(working("One."), steer("Go on.\nBlocked on: the caller"), working("Two."), event(),
                      said("Done.")) == (["Done."], 2)


class TestALaneThatDidNotFinish:
    def test_a_report_it_wrote_four_steps_before_comes(self, lane):
        steps = [r for i in range(4) for r in (working(f"Step {i}."), event())]
        assert brings(working("Reading."), event(), working(SHORT_REPORT), event(), *steps, finished=False) == (
            [SHORT_REPORT, "Step 1.", "Step 2.", "Step 3."], 2)

    def test_its_last_three_messages_come(self, lane):
        steps = [r for i in range(9) for r in (working(f"Step {i}."), event())]
        assert brings(*steps, finished=False) == (["Step 6.", "Step 7.", "Step 8."], 6)

    def test_a_report_it_wrote_before_comes_too(self, lane):
        steps = [r for i in range(4) for r in (working(f"Step {i}."), event())]
        assert brings(working("Reading."), event(), said("The report, with no line."), *steps, finished=False) == (
            ["The report, with no line.", "Step 1.", "Step 2.", "Step 3."], 2)


class TestTheLine:
    @pytest.mark.parametrize("line", [
        "Blocked on: x", "- Blocked on: x", "* Blocked on: x", "> Blocked on: x", "**Blocked on:** x",
        "**Blocked on**: x", "**Blocked on: x**", "_Blocked on:_ x", "## Blocked on: x", "5. Blocked on: x",
        "5. **Blocked on:** x", "2) Blocked on: x", "   blocked ON : x"])
    def test_a_line_that_starts_with_blocked_on(self, lane, line):
        row, closing = f"Done.\n{line}", "And a closing message, the longest of all of them by far."
        assert brings(working(row), event(), working("After."), event(), said(closing)) == ([row, "After.", closing], 0)

    @pytest.mark.parametrize("line", [
        "I am Blocked on: x", "Blocked on (you): x", "Blocked on x", "`Blocked on:` ends a report",
        "#Blocked on: x", "Not blocked on: x", "Unblocked on: x"])
    def test_a_line_that_does_not(self, lane, line):
        row = f"Done.\n{line}"
        assert brings(working(row), event(), working("After that, a longer message than all the rest."), event(),
                      said("And a closing message, the longest of all of them by far.")) == (
            ["And a closing message, the longest of all of them by far."], 2)

    @pytest.mark.parametrize("run", ["\n", " ", "> ", "*", "-\n", "* "])
    def test_a_long_run_of_blanks_costs_nothing(self, run):
        limit = bound(0.5)
        # A short one first: a pattern that costs more than the run's length
        # fails there and never holds the suite.
        for times in (1_600, 20_000):
            for text in (f"Reading.{run * times}", f"Blocked on{run * times}", f"{run * times}Blocked"):
                started = time.perf_counter()
                assert lanes._BLOCKED_ON_RE.search(text) is None
                # A lane that was cut short asks the same pattern.
                assert lanes.report_missing("limit", "failed", text, [], []) is True
                assert time.perf_counter() - started < limit


class TestTheRealMark:
    """The mark the rule rests on is the engine's own: the pump writes it."""

    @staticmethod
    async def _pump(events: list[CommonEvent]) -> None:
        """A turn of ``events`` through the real pump, its rows on the lane."""
        queue: asyncio.Queue = asyncio.Queue()
        for ev in [*events, CommonEvent(type=DONE, data={}), CommonEvent(type=PRODUCER_DONE, data={})]:
            queue.put_nowait(ev)
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=LANE, session_id="sess-lane", producer=producer, event_queue=queue,
                                          perm_queue=None, chat_owner="user-1", chat_agent="pa")
        stream_pump._active_pumps[LANE] = pump
        try:
            await pump.start()
        finally:
            stream_pump._chat_streaming_state.pop(LANE, None)
            producer.cancel()

    @pytest.mark.asyncio
    async def test_the_words_before_a_tool_call_are_working_messages(self, lane):
        def step(n: int) -> list[CommonEvent]:
            return [CommonEvent(type=TEXT, data={"content": f"Step {n}."}), note_mark(),
                    CommonEvent(type=TOOL_USE, data={"name": "Bash", "tool_id": f"t{n}"}),
                    CommonEvent(type=TOOL_RESULT, data={"name": "Bash", "tool_id": f"t{n}"})]
        await self._pump([*step(1), *step(2), CommonEvent(type=TEXT, data={"content": "The report.\n"}),
                          CommonEvent(type=TEXT, data={"content": LINE})])
        assert lanes._collect_lane_output_since(LANE, report_only=True) == (REPORT, 2)
        assert lanes._collect_lane_output_since(LANE) == (f"Step 1.\n\nStep 2.\n\n{REPORT}", 0)

    @pytest.mark.asyncio
    async def test_one_message_of_claude_may_be_two_rows(self, lane):
        # Its summary of the words before (a narration block), then words of
        # its own, then the call.
        def stream(kind: str, **event) -> dict:
            return {"type": "stream_event", "event": {"type": kind, **event}}
        summary = {"type": "thinking", "thinking": "Read it. Next the run."}
        claude = ClaudeCLIEventTranslator("sess-lane")
        frames = [
            stream("message_start", message={}),
            stream("content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}),
            {"type": "assistant", "narration_block_indexes": [0], "message": {"content": [summary]}},
            stream("content_block_stop", index=0),
            stream("content_block_start", index=1, content_block={"type": "text", "text": ""}),
            stream("content_block_delta", index=1, delta={"type": "text_delta", "text": "I run it."}),
            stream("content_block_stop", index=1),
            stream("content_block_start", index=2, content_block={"type": "tool_use", "id": "t1", "name": "Bash"}),
        ]
        await self._pump([*(e for f in frames for chunk in claude.feed(f) for e in cli_chunk_to_events(chunk)),
                          CommonEvent(type=TOOL_RESULT, data={"name": "Bash", "tool_id": "t1"}),
                          CommonEvent(type=TEXT, data={"content": LONG_CLOSING})])
        marked = [m["content"].strip() for m in task_store.get_chat_messages(LANE) if m["event_data"] == NOTE_ROW]
        assert marked == ["Read it. Next the run.", "I run it."]
        assert lanes._collect_lane_output_since(LANE, report_only=True) == (LONG_CLOSING, 1)


LEFT_OUT_2 = f'[2 working messages left out. peek_session(chat_id="{LANE}", depth=50) shows the latest.]'


class TestTheResult:
    """The words the delegating agent reads, and the card's."""

    @pytest.fixture
    def send(self, lane, monkeypatch):
        """``finish_report`` of a lane on its real rows, up to the words it
        hands the delivery."""
        got: dict = {}

        async def _do_deliver(session_id, agent, result_prompt, task, **kw):
            got.update(prompt=result_prompt, **kw)

        async def _quiet(chat_id, **kw):
            return None

        monkeypatch.setattr(delivery, "_do_deliver", _do_deliver)
        monkeypatch.setattr(lanes, "_await_lane_quiescence", _quiet)

        def _send(status="completed", *, template=None, output="", worker_chat_id=LANE, **kw):
            monkeypatch.setattr(delivery.task_store, "get_dynamic_task", lambda tid: {
                "on_complete_agent": "pa", "on_complete_session_id": "sess-1", "on_complete_chat_id": None,
                "on_complete_prompt": template or _callback_prompt(False)})
            got.clear()

            async def run():
                await owed_result(TaskDefinition(id="task-1", name="sub", agent="pa", prompt="p", scope="agent"),
                                  status, output, worker_chat_id=worker_chat_id, **kw)
                for _ in range(200):
                    if got:
                        return
                    await asyncio.sleep(0.01)

            asyncio.run(run())
            return dict(got)
        return _send

    ROWS = (working("Reading."), event(), working("Writing."), event(), said(REPORT))

    def test_the_agent_reads_the_line_and_the_report_the_card_the_report(self, send):
        write(*self.ROWS)
        got = send()
        assert f"\n\nOutput:\n{LEFT_OUT_2}\n\n{REPORT}\n\nReview the result" in got["prompt"]
        assert got["prompt"].startswith("[BACKGROUND_TASK_RESULT]\n")
        assert got["output_text"] == REPORT and got["report_missing"] is False

    def test_nothing_left_out_says_nothing(self, send):
        write(said(REPORT))
        got = send()
        assert f"\n\nOutput:\n{REPORT}\n\nReview the result" in got["prompt"]
        assert "left out" not in got["prompt"]

    def test_one_message_left_out(self):
        assert lanes.left_out_note(1, "c-1") == (
            '[1 working message left out. peek_session(chat_id="c-1", depth=50) shows the latest.]')

    @pytest.mark.parametrize("template", [
        _callback_prompt(True),
        "[BACKGROUND_TASK_RESULT]\n{{output}}",        # or set through the API
        "{{report}}\n\nand whole:\n{{output}}"], ids=["full_trail", "stored by 2.0", "both words"])
    def test_the_full_trail_brings_every_message(self, send, template):
        write(*self.ROWS)
        got = send(template=template)
        whole = f"Reading.\n\nWriting.\n\n{REPORT}"
        assert got["output_text"] == whole and whole in got["prompt"]
        assert "left out" not in got["prompt"] and "{{" not in got["prompt"]

    def test_a_lane_a_limit_ended_says_why_and_brings_its_last_three(self, send):
        write(*[r for i in range(9) for r in (working(f"Step {i}."), event())])
        got = send("failed", cut_short="limit")
        first, _, rest = got["prompt"].partition("\n\n")
        assert first == ("[The worker ended without a report: the usage limit was reached. Its last messages below "
                         f'are not the outcome. Continue the lane with delegate(continue_id="{LANE}") to get the '
                         "report.]")
        assert rest.startswith("[BACKGROUND_TASK_RESULT]\n") and "status=failed" in rest
        assert "[6 working messages left out." in rest
        assert got["output_text"] == "Step 6.\n\nStep 7.\n\nStep 8." and got["report_missing"] is True

    def test_a_lane_a_person_stopped_keeps_its_first_line(self, send):
        # Its shape says completed: the chat's own flag tells the Stop.
        write(*[r for i in range(9) for r in (working(f"Step {i}."), event())])
        task_store.update_chat(LANE, last_turn_aborted=True)
        got = send("completed")
        assert got["status"] == "user_interrupted" and got["report_missing"] is False
        assert got["prompt"].startswith("[BACKGROUND_TASK_RESULT]\n")
        assert "status=user_interrupted" in got["prompt"].partition("\n\n")[0]
        assert got["output_text"] == "Step 6.\n\nStep 7.\n\nStep 8."

    def test_a_lane_that_failed_a_check_brings_its_last_three(self, send):
        write(*[r for i in range(9) for r in (working(f"Step {i}."), event())])
        assert send("failed")["output_text"] == "Step 6.\n\nStep 7.\n\nStep 8."

    def test_a_report_that_quotes_a_token_comes_as_written(self, send):
        quoted = "It reads {{status}}, {{chat_id}} and {{output}}. A path: C:\\1\\g<0>.\n\n" + LINE
        write(said(quoted))
        got = send()
        assert quoted in got["prompt"] and got["output_text"] == quoted

    def test_a_token_nobody_fills_stays(self, send):
        write(said("Done."))
        assert send(template="{{report}} {{mine}}")["prompt"] == "Done. {{mine}}"

    def test_a_collection_that_fails_brings_the_runs_own_text(self, send, monkeypatch):
        write(*self.ROWS)

        def _fails(*a, **k):
            raise RuntimeError("the store is away")
        monkeypatch.setattr(lanes, "_collect_lane_output_since", _fails)
        got = send(output="Reading.\n\nThe report.")
        assert got["output_text"] == "Reading.\n\nThe report." and "left out" not in got["prompt"]

    def test_a_lane_that_never_started_brings_its_words(self, send):
        write(*self.ROWS)
        got = send("failed", output="It was not started.", worker_chat_id="", lane_chat_id=LANE)
        assert got["output_text"] == "It was not started." and "left out" not in got["prompt"]

    def test_a_round_bounded_by_a_later_one(self, send, monkeypatch):
        first = write(said("An earlier round."))
        until = write(*self.ROWS)
        write(working("The later round's."), said("The later round's report."))
        monkeypatch.setattr(delivery, "_lane_until", lambda run_id, chat_id: until)
        assert send(output_cursor=first)["output_text"] == REPORT
