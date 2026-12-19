"""A value OtoDock puts into a sentence of its own (a card's text, a notice):
one line, with no mark that turns the text's direction, of a bounded
length, so the value cannot end a line, start one or reorder the words that
the platform wrote around it."""

from __future__ import annotations

import re
from typing import Any

#: The longest name (an agent's, a person's, a tool's) a notice or a card
#: puts into a sentence of its own, and the longest free text it quotes (a
#: request's reason).
NAME_LIMIT = 80
TEXT_LIMIT = 300
#: What a value never brings into a sentence of OtoDock's (whitespace is
#: folded to one space first): C0 and C1 controls, lone surrogates, the marks
#: that turn the direction of the text after them, the zero-width and
#: invisible marks with the byte-order mark, and the tag letters (from
#: e0000). ZWNJ and ZWJ (200c, 200d) stay for composite emoji and Persian or
#: Indic text. The Notebook and a chat's title read the same set.
UNSAFE_MARKS = re.compile(
    "[\u0000-\u001f\u007f-\u009f\ud800-\udfff\u061c\u200b\u200e\u200f"
    "\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]"
)


def one_line(value: Any, limit: int = 0) -> str:
    """``value`` as one line: its line breaks and runs of space folded, the
    marks of ``UNSAFE_MARKS`` taken out and, with ``limit``, cut to that many
    characters, an ellipsis last."""
    text = " ".join(UNSAFE_MARKS.sub("", " ".join(str(value).split())).split())
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text
