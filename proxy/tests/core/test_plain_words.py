"""A value OtoDock puts into a sentence of its own goes through one owner,
``core/plain_words.one_line``: one line, the marks of ``UNSAFE_MARKS`` gone,
a bound when asked. A card adds its quote marks (``services/cards/actions``);
the Notebook and a chat's title read the same set of marks."""

from __future__ import annotations

import pytest

from core import plain_words
from services.cards import actions

# One value for each family of marks, each between two letters.
_FAMILIES = {
    "a line break": "\n", "a tab": "\t", "a C0 control": "\x07", "a C1 control": "\x85",
    "the Arabic letter mark": "\u061c", "a left-to-right mark": "\u200e", "a right-to-left mark": "\u200f",
    "an embedding": "\u202a", "an override": "\u202e", "an isolate": "\u2066", "a pop": "\u2069",
    "a zero-width space": "\u200b", "a word joiner": "\u2060", "an invisible operator": "\u2064",
    "the byte-order mark": "\ufeff", "a lone surrogate": "\ud800",
    "a tag letter": "\U000e0041", "the cancel tag": "\U000e007f",
}


@pytest.mark.parametrize("family", sorted(_FAMILIES))
def test_a_mark_of_every_family_leaves_one_line(family):
    out = plain_words.one_line(f"a{_FAMILIES[family]}b")
    assert out in ("ab", "a b") and "\n" not in out, (family, out)


def test_the_marks_that_shape_text_stay():
    # ZWNJ and ZWJ join composite emoji and Persian or Indic letters.
    assert plain_words.one_line("می‌خواهم \U0001f469‍\U0001f4bb") == \
        "می‌خواهم \U0001f469‍\U0001f4bb"


def test_a_long_value_is_cut_at_its_bound():
    out = plain_words.one_line("word " * 100, limit=plain_words.NAME_LIMIT)
    assert len(out) == plain_words.NAME_LIMIT and out.endswith("…")
    assert plain_words.one_line("word " * 100) == ("word " * 100).strip()


def test_a_card_adds_only_its_quote_marks():
    for mark in ('"', "“", "”", "«", "「", "＂", "″",
                 "ʺ", "˝", "❝", "❞", "〟", "〃", "״"):
        assert actions.one_line(f"say{mark}x") == "say'x", repr(mark)
    assert actions.one_line("‘file’ it’s") == "‘file’ it’s"
    assert actions.quoted("a\u202e\u200b\nb") == '"a b"'


def test_the_notebook_and_a_chats_title_read_the_same_marks():
    from api.agents.chats import _sanitize_title
    from services.notebook.entries import clean_text
    value = "safe\u202etitle\u200b\u061c one\ntwo"
    assert clean_text(value) == _sanitize_title(value) == plain_words.one_line(value) == "safetitle one two"


def test_the_three_card_values_pass_the_helper(monkeypatch):
    # The department-set card's title for a set the catalog does not hold,
    # the install card's names, and the source agent's name on an app's
    # update card.
    import asyncio

    from api.cards import actions_team
    from services.apps import app_follow

    async def no_set(params):
        return {}, None, []
    monkeypatch.setattr(actions, "_set_of", no_set)
    words = asyncio.run(actions._set_words({"set_slug": 'x"y\nz'}, None))
    assert words["title"] == "Install the \"x'y z\" department"

    async def registry():
        return {}
    monkeypatch.setattr(actions, "_registry", registry)
    monkeypatch.setattr(actions.sets, "template_entry", lambda reg, slug: {"display_name": "Sales\u202e “desk”"})
    monkeypatch.setattr(actions, "run_db", lambda fn, *a: _done(""))
    words = asyncio.run(actions._install_words({"template_slug": "sales", "target_slug": "sales\u200b-2"}, None))
    assert words["title"] == "Install Sales 'desk'"
    assert words["text"].startswith("Installs the Sales 'desk' template as the agent sales-2.")

    monkeypatch.setattr(app_follow, "parse", lambda row: {"agent": "a", "slug": "s"})
    monkeypatch.setattr(app_follow, "state", lambda row: {"source": {"agent_name": "Ops\u202e\nteam “A”"}})
    assert actions_team._followed_words({"title": "Board", "slug": "board"})[1] == "Ops team 'A'"


async def _done(value):
    return value
