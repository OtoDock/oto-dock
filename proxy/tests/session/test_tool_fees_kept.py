"""What a session's book keeps of a call's arguments (``mcp_cost_engine.kept``)
is everything ``evaluate`` reads of them. A rule ``evaluate`` learns to read and
``kept`` does not would price a Claude Code call by half of its arguments, and
every other engine's by the whole. So this file fails when a price row gets a
field, a kind of value or a key that ``kept`` does not know. Whoever teaches
the one teaches the other, then this file."""

from __future__ import annotations

import dataclasses
import itertools
import json
from pathlib import Path

import pytest

from core.events import tool_fees
from services.mcp import mcp_cost_engine
from services.mcp.mcp_registry import CostRule, CostsBlock, _parse_costs_block
from tests.session import _claude_frames as cf

MCPS = Path(__file__).resolve().parents[3] / "mcps"


def _bundled() -> dict[str, CostsBlock]:
    blocks = {}
    for path in sorted(MCPS.glob("*/*/manifest.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("costs"):
            blocks[data["name"]] = _parse_costs_block(data["costs"], data["name"])
    return blocks


class _Read(dict):
    """A call's arguments that remember which of them were looked at."""

    def __init__(self, *a):
        super().__init__(*a)
        self.looked: set[str] = set()

    def __contains__(self, key):
        self.looked.add(key)
        return super().__contains__(key)

    def __getitem__(self, key):
        self.looked.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.looked.add(key)
        return super().get(key, default)

    def _all(self):
        self.looked.update(dict.keys(self))

    def __iter__(self):
        self._all()
        return super().__iter__()

    def keys(self):
        self._all()
        return super().keys()

    def values(self):
        self._all()
        return super().values()

    def items(self):
        self._all()
        return super().items()


def _names(value) -> set[str]:
    """Every word a row holds that could name an argument: its keys at any
    depth and its texts, whatever field they stand in."""
    if isinstance(value, dict):
        return {str(k) for k in value} | set().union(*map(_names, value.values()), set())
    if isinstance(value, (list, tuple)):
        return set().union(*map(_names, value), set())
    return {value} if isinstance(value, str) and value else set()


def _fitting(rule: CostRule, filler: object) -> dict:
    """Arguments this row matches, and the filler under every other word."""
    args = dict.fromkeys(_names(dataclasses.asdict(rule)), filler)
    for key, wanted in rule.match.items():
        args[key] = wanted[0] if isinstance(wanted, list) else filler if isinstance(wanted, dict) else wanted
    return args


def _price(args: dict, costs: CostsBlock, tool: str, answer: str) -> tuple | None:
    hit = mcp_cost_engine.evaluate("x", tool, args, costs, tool_result=answer)
    return None if hit is None else dataclasses.astuple(hit)


ROWS = [(name, i) for name, block in _bundled().items() for i in range(len(block.rules))]
FILLERS = [
    3, "4", 2.5, "00007", ["a.png", "b.png", "c.png"], [], {}, {"a": 1}, "", None, True, False, -3, "1e3", "7.5", "nan", "inf",
    ["y"] * 10_000, [[]], {"a": "x" * 5000}, "x" * 5000, " " * 5000, " " * 5000 + "7" + " " * 5000, "0" * 600 + "7",
    "-" + "0" * 600 + "7", "0" * 600 + "7.5", "0" * 600 + "1e3", "9" * 400, "9" * 600, "9" * 5000,
    "٣" * 600, float("inf"), float("-inf"), float("nan"), 10 ** 400, -(10 ** 400), 1e308,
    "4.0", "1e30", "-7.5", "1e400", "-inf", "-" + "9" * 5000, "0" * 5000 + "7", "0" * 5000 + "7.5", "0" * 600 + "nan",
    "0" * 600 + "1e400", " " * 600 + "inf", "1" * 600 + " pictures",
]


def test_the_bundled_tools_with_prices_are_read():
    assert {name for name, _i in ROWS} >= {"image-gen-mcp", "image-search-mcp", "video-gen-mcp"}


def test_every_bundled_row_that_reads_a_number_names_its_most():
    """So the default, which is for an admin's own tool, touches none."""
    unnamed = [(name, i) for name, i in ROWS if (_bundled()[name].rules[i].multiply_by or _bundled()[name].rules[i].extra)
               and not _bundled()[name].rules[i].multiply_max]
    assert unnamed == []


def test_a_row_has_no_field_the_book_does_not_know():
    assert {f.name for f in dataclasses.fields(CostRule)} == {
        "tool", "amount", "match", "multiply_by", "multiply_max", "result_has", "extra"}
    assert {f.name for f in dataclasses.fields(CostsBlock)} == {"currency", "provider", "rules"}


@pytest.mark.parametrize("wanted", [{"present": False}, {"present": True, "min": 1}, {"min": 1}, [["a"]], [{"a": 1}],
                                    [[1]]])
def test_a_row_matches_a_scalar_a_list_of_scalars_or_presence_and_nothing_else(wanted):
    """``kept`` keeps of a list its length and of an object whether it is
    empty: no row's value is either."""
    with pytest.raises(ValueError, match="match"):
        _parse_costs_block({"currency": "USD", "provider": "walk", "rules": [
            {"tool": "make", "match": {"kind": wanted}, "amount": 1.0}]}, "walk-cost")


@pytest.mark.parametrize(("name", "i"), ROWS)
def test_the_engine_looks_at_no_argument_the_book_drops(name, i):
    costs = _bundled()[name]
    rule = costs.rules[i]
    tool = "make" if rule.tool == "*" else rule.tool
    alone = dataclasses.replace(costs, rules=[rule])
    args = _Read(_fitting(rule, 3))
    assert _price(args, alone, tool, rule.result_has or "Made.") is not None
    looked = args.looked & set(dict.keys(args))
    assert looked <= set(mcp_cost_engine.kept(tool, dict(args), alone)), (
        "evaluate reads an argument that kept drops: teach it")


@pytest.mark.parametrize(("name", "i"), ROWS)
def test_a_kept_call_costs_what_the_whole_one_does(name, i):
    costs = _bundled()[name]
    rule = costs.rules[i]
    tool = "make" if rule.tool == "*" else rule.tool
    for filler, answer in itertools.product(FILLERS, {rule.result_has or "Made.", "Made."}):
        args = _fitting(rule, filler)
        assert _price(mcp_cost_engine.kept(tool, args, costs), costs, tool, answer) == _price(args, costs, tool, answer), args


NAME = "mcp__walk-cost__make"


def _through_the_book(args: dict, answer: str = "Made."):
    tool_fees._books.clear()
    tool_fees.claude_answers("s-kept", cf.called("t1", NAME, args))
    [got] = tool_fees.claude_answers("s-kept", cf.answer("t1", answer))
    return got["tool_input"]


@pytest.mark.parametrize(("args", "price"), [
    ({"model": "seedance-2.5", "seconds": 25, "reference_seconds": 25, "pictures": ["a.png", "b.png", "c.png"]}, 20.03),
    ({"model": "seedance-2.5", "seconds": 25, "reference_seconds": "25", "prompt": "x" * 3_000_000}, 20.0),
    ({"model": "seedance-2.5", "seconds": 25, "pictures": ["x" * 1000] * 5000}, 22.5),
    ({"model": "seedance-2.5", "seconds": 25, "draft_id": "d-1"}, 2.0),
    ({"draft_id": ["x" * 3_000_000]}, 2.0), ({"draft_id": {"id": "x" * 3_000_000}}, 2.0), ({"draft_id": "x" * 3_000_000}, 2.0),
    ({"draft_id": [], "model": "seedance-2.5"}, 0.5), ({"draft_id": {}, "model": "seedance-2.5"}, 0.5),
    ({"draft_id": " ", "model": "seedance-2.5"}, 2.0), ({"draft_id": "", "model": "seedance-2.5"}, 0.5),
    # A text past every number counts the default, which is the most here, and one below counts none.
    ({"model": "seedance-2.5", "seconds": "9" * 5000}, 500.0), ({"model": "seedance-2.5", "seconds": "-" + "9" * 5000}, 0.5),
    ({"model": "seedance-2.5", "seconds": 1, "reference_seconds": " " * 600 + "1e400"}, 300.5),
    ({"model": "seedance-2.5", "seconds": 1, "reference_seconds": "-" + "9" * 5000}, 0.5),
    ({"model": "seedance-2.5", "seconds": "0" * 5000 + "7.5"}, 3.5), ({"model": "seedance-2.5", "seconds": "0" * 5000 + "nan"}, 0.5),
])
def test_a_call_with_references_costs_through_the_book_what_it_costs(monkeypatch, args, price):
    """What AI video's rows read: an extra argument's number, a list's length,
    and whether an argument is there at all."""
    block = _parse_costs_block({"currency": "USD", "provider": "walk", "rules": [
        {"tool": "make", "match": {"draft_id": {"present": True}}, "amount": 2.0},
        {"tool": "make", "match": {"model": "seedance-2.5"}, "amount": 0.5, "multiply_by": "seconds",
         "extra": {"reference_seconds": 0.3, "pictures": 0.01}}]}, "walk-cost")
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", lambda name: ("walk-cost", "make", block))
    kept = _through_the_book(args)
    assert len(repr(kept)) < 2000
    assert tool_fees.fee_of(NAME, kept, "Made.").amount == tool_fees.fee_of(NAME, args, "Made.").amount == price
