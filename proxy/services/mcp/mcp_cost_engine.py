"""Generic per-tool cost evaluator for MCP manifests.

Pure functions with no side effects. ``core/events/tool_fees.fee_of`` asks
``evaluate`` for the price of a call that worked, with the arguments and the
text of the engine's own answer (``TOOL_ANSWER``); the pump adds a hit to the
chat's total and to a per-(provider, model) bucket that becomes one
usage_records row per bucket at turn end. ``kept`` is what a session's book
keeps of a call until its answer comes: the two read the same of a row.

Manifest schema lives in `services/mcp/mcp_manifest_types.py::CostsBlock`.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from services.mcp.mcp_registry import CostRule, CostsBlock

logger = logging.getLogger(__name__)


@dataclass
class CostHit:
    amount: float       # final cost (base × multiplier + the extras), rounded to 6 dp
    provider: str       # from manifest costs.provider
    model: str          # from match.get("model", "") — empty for MCPs that don't dispatch on model
    currency: str       # "USD" for v1


def _fold(value: str) -> str:
    """A value as the tools read an enum member (``mcps/_shared/tool_args.py``):
    case, and ``-`` or a space read as ``_``."""
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _same(given: object, wanted: object) -> bool:
    """Whether an argument is the row's value: two strings as the tool reads
    them (a near spelling the tool takes as that member costs as that member),
    anything else by equality."""
    if isinstance(given, str) and isinstance(wanted, str):
        return _fold(given) == _fold(wanted)
    return given == wanted


def _present(value: object) -> bool:
    """Given with a value: ``null``, ``""``, ``[]`` and ``{}`` are not."""
    return value not in (None, "", [], {})


def _matches(rule: CostRule, tool_name: str, tool_input: dict, tool_result: str | None) -> bool:
    """Does this rule apply to this call?

    A ``match`` value is a SCALAR (the same value, ``_same``), a LIST (one of
    them) — the list form lets one rule cover several arg values that
    share a price tier (e.g. all non-square aspect ratios) — or ``{"present":
    true}`` (the argument is given and not empty, ``_present``). An absent key never matches, so a rule
    keyed on an omitted arg falls through to a broader rule (with first-match-wins
    ordering, list the most specific rules first). A ``result_has`` rule also needs
    those words in the first sentence of the tool's answer, the tool's own words (a
    path the caller chose comes later); an answer with no text matches none."""
    if rule.tool != "*" and rule.tool != tool_name:
        return False
    if rule.result_has and not (isinstance(tool_result, str)
                                and rule.result_has in tool_result.partition(". ")[0] + "."):
        return False
    for k, v in rule.match.items():
        if k not in tool_input:
            return False
        if isinstance(v, dict):
            if not _present(tool_input[k]):
                return False
        elif isinstance(v, list):
            if not any(_same(tool_input[k], member) for member in v):
                return False
        elif not _same(tool_input[k], v):
            return False
    return True


# The most any one number of a call counts on a row that names no
# ``multiply_max``: ``multiply_by``'s, and each of ``extra``'s.
DEFAULT_MULTIPLY_MAX = 1000


def _number(value: Any) -> Any:
    """A text as the number it writes, any other value as it is."""
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
    return value


def _bounded(rule: CostRule, whole: Callable[[Any], int], number: Any, least: int) -> int:
    """``number`` as a whole one, ``least`` or more and the row's
    ``multiply_max`` at most. An infinite one is the maximum: an error or a
    nought here would charge the call nothing."""
    most = rule.multiply_max or DEFAULT_MULTIPLY_MAX
    try:
        return min(max(least, whole(number)), most)
    except OverflowError:
        return least if number == -math.inf else most


def _multiplier(rule: CostRule, tool_input: dict) -> int:
    """The multiplier from ``multiply_by`` (``_bounded``): a part of one is cut
    off, and what is missing, garbage or below one is 1."""
    if not rule.multiply_by:
        return 1
    try:
        return _bounded(rule, int, _number(tool_input.get(rule.multiply_by, 1)), 1)
    except (TypeError, ValueError):
        return 1


def _count(rule: CostRule, raw: object) -> int:
    """How many of an ``extra`` argument a call sends (``_bounded``): a number
    rounded up (a numeric text as the tool's own check reads it), a list's
    length (a range: a list as ``kept`` has it), else none. A bool is no number
    and nothing counts below zero. A text that is no number is none with a
    warning, and a number that is none (``nan``) is one with it."""
    if isinstance(raw, bool):
        return 0
    number = len(raw) if isinstance(raw, (list, range)) else _number(raw)
    if not isinstance(number, (int, float)):
        if isinstance(number, str):
            logger.warning("mcp_cost_engine: an argument holds no number that counts")
        return 0
    try:
        return _bounded(rule, math.ceil, number, 0)
    except ValueError:
        logger.warning("mcp_cost_engine: an argument holds no number that counts")
        return 1


def _extra(rule: CostRule, tool_input: dict) -> float:
    """The rule's ``extra`` prices, each times its argument's ``_count``."""
    return sum(price * _count(rule, tool_input.get(arg)) for arg, price in rule.extra.items())


def _dearest(rule: CostRule, tool_input: dict) -> float:
    """The row's dearest price that the call has once."""
    return max([rule.amount, *(price for arg, price in rule.extra.items() if _count(rule, tool_input.get(arg)))])


# The longest text ``kept`` keeps as it is, where no row's value is longer.
_TEXT_MAX = 512


def kept(tool_name: str, tool_input: dict, costs_block: CostsBlock) -> dict:
    """What a price of this tool can read of a call's arguments, bounded in
    size: the ones its rules match on, multiply by and add, each as ``_held``
    has it. ``evaluate`` prices it as it prices the whole arguments."""
    rules = [r for r in costs_block.rules if r.tool in ("*", tool_name)]
    keys = {key for r in rules for key in (*r.match, r.multiply_by, *r.extra) if key}
    values = [v for r in rules for m in r.match.values() for v in (m if isinstance(m, list) else [m])]
    longest = max([_TEXT_MAX, *(len(v.lower()) for v in values if isinstance(v, str))])
    return {key: _held(tool_input[key], longest) for key in keys & tool_input.keys()}


def _held(value: object, longest: int) -> object:
    """An argument that reads the same: a text no longer than one and one
    more of ``longest``, a list as the range of its length, an object as
    whether it is empty. A number is bounded by the JSON reader's own limit."""
    if isinstance(value, str):
        return _short(value, longest)
    if isinstance(value, list):
        return range(len(value)) if value else []
    if isinstance(value, dict):
        return {"": None} if value else {}
    return value


def _short(text: str, longest: int) -> str:
    """A text no longer than ``longest`` as it is, else one of that length
    and one more that reads the same: the same number when it is one, and
    equal to no rule's value."""
    bare = text if len(text) <= longest else text.strip()
    if len(bare) <= longest:
        return bare or text[:1]
    number = _number(bare)
    if isinstance(number, str) or number != number:
        return bare[:longest] + "…"
    if number in (math.inf, -math.inf):
        return ("-" if number < 0 else "") + "9" * (longest + 1)
    return str(number).zfill(longest + 1)[:longest + 1]


def handed_on(tool_result: str | None) -> bool:
    """A call's answer that hands its work on to a tool's job: its first line
    is the job's hand-on line (``services/tool_jobs/jobs.HANDED_ON``, the
    shared helper's same text)."""
    from services.tool_jobs.jobs import HANDED_ON
    return isinstance(tool_result, str) and tool_result.split("\n", 1)[0].startswith(HANDED_ON)


def evaluate(
    mcp_name: str,
    tool_name: str,
    tool_input: dict | None,
    costs_block: CostsBlock | None,
    tool_result: str | None = None,
) -> CostHit | None:
    """Return a CostHit if a rule matches, else None.

    `tool_input is None` returns None rather than falling through to a
    catch-all rule — silent catch-all matching on missing args is exactly
    the kind of bug we want to avoid.
    """
    if costs_block is None or not costs_block.rules:
        return None
    if tool_input is None:
        logger.warning(
            "mcp_cost_engine: tool_input missing for %s/%s — skipping cost evaluation",
            mcp_name, tool_name,
        )
        return None
    if handed_on(tool_result):
        # The call handed its work to a job: the job counts it when its work
        # arrives or was billed (services/tool_jobs), never this answer.
        return None

    for rule in costs_block.rules:
        if _matches(rule, tool_name, tool_input, tool_result):
            mult = _multiplier(rule, tool_input)
            amount = rule.amount * mult + _extra(rule, tool_input)
            if not math.isfinite(amount):
                logger.warning("mcp_cost_engine: a call's price is past every number, counted once")
                amount = _dearest(rule, tool_input)
            amount = round(amount, 6)
            return CostHit(
                amount=amount,
                provider=costs_block.provider,
                model=str(rule.match.get("model", "")),
                currency=costs_block.currency,
            )
    return None


def find_costs_block_for_tool(tool_name_with_prefix: str) -> tuple[str, str, CostsBlock] | None:
    """Resolve `mcp__{server}__{tool}` to (mcp_name, plain_tool, costs_block).

    Returns None if the prefix doesn't match an MCP, the MCP has no costs
    block, or the tool name can't be parsed. Mirrors the MCP-name lookup
    pattern used by `mcp_output_relocation` in the pump's TOOL_RESULT
    handler.
    """
    if not tool_name_with_prefix.startswith("mcp__"):
        return None
    parts = tool_name_with_prefix.split("__", 2)
    if len(parts) < 3:
        return None
    server_name = parts[1]
    plain_tool = parts[2]
    # Lazy import — avoids a circular import (mcp_registry imports many
    # things that may eventually import this module).
    from services.mcp import mcp_registry
    for n, m in mcp_registry.get_all_manifests().items():
        if (m.server_name or m.name) == server_name and m.costs is not None:
            return (n, plain_tool, m.costs)
    return None
