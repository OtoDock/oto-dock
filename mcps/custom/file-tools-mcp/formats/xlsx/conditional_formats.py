"""write_xlsx's conditional-format rules."""

import re

from formats.xlsx.formulas import normalize
from formats.xlsx.opkit import (
    _A1_REF_RE,
    _refuse_unsafe,
    _sqref_intersects,
    _strip_leading_eq,
    _xl_color,
)
from results import Code, NoOp, OpCtx, OpError

_CF_RULE_TYPES = ("cell_is", "formula", "color_scale", "data_bar", "icon_set")


_CF_RULE_ALIASES = {
    "cellis": "cell_is", "cell": "cell_is", "value": "cell_is",
    "expression": "formula", "colorscale": "color_scale", "colourscale": "color_scale",
    "databar": "data_bar", "iconset": "icon_set", "icons": "icon_set",
}


# Operator spellings → the cellIs operator; symbols and snake_case included.
_CF_COMPARISONS = {
    "greaterthan": "greaterThan", ">": "greaterThan", "gt": "greaterThan",
    "lessthan": "lessThan", "<": "lessThan", "lt": "lessThan",
    "between": "between", "notbetween": "notBetween",
    "equal": "equal", "equals": "equal", "=": "equal", "==": "equal", "eq": "equal",
    "notequal": "notEqual", "!=": "notEqual", "<>": "notEqual", "ne": "notEqual",
    "greaterthanorequal": "greaterThanOrEqual", ">=": "greaterThanOrEqual",
    "ge": "greaterThanOrEqual",
    "lessthanorequal": "lessThanOrEqual", "<=": "lessThanOrEqual", "le": "lessThanOrEqual",
}


# Text operators are not valid on a cellIs rule; Excel writes them as an
# expression rule over the range's top-left cell, so that is what we emit.
_CF_TEXT_OPERATORS = {
    "containstext": "containsText", "contains": "containsText",
    "notcontains": "notContains", "notcontainstext": "notContains",
    "doesnotcontain": "notContains",
    "beginswith": "beginsWith", "startswith": "beginsWith",
    "endswith": "endsWith",
}


_CF_TEXT_EXPR = {
    "containsText": "NOT(ISERROR(SEARCH({t},{tl})))",
    "notContains": "ISERROR(SEARCH({t},{tl}))",
    "beginsWith": "LEFT({tl},LEN({t}))={t}",
    "endsWith": "RIGHT({tl},LEN({t}))={t}",
}


_ICON_SETS = (
    "3Arrows", "3ArrowsGray", "3Flags", "3Signs", "3Symbols", "3Symbols2",
    "3TrafficLights1", "3TrafficLights2", "4Arrows", "4ArrowsGray", "4Rating",
    "4RedToBlack", "4TrafficLights", "5Arrows", "5ArrowsGray", "5Quarters", "5Rating",
)


# Characters that make an operand an expression rather than bare text.
_CF_EXPR_CHARS = set("()<>=+-*/&$!:")


# The keys the nested `params` form may carry (the flat rule keys).
_CF_PARAM_KEYS = (
    "operator", "formula", "fill_color", "font_color", "bold", "italic", "stop_if_true",
    "colors", "start_type", "start_value", "start_color", "mid_type", "mid_value", "mid_color",
    "end_type", "end_value", "end_color", "color", "show_value", "min_length", "max_length",
    "icon_style", "threshold_type", "values", "percent", "reverse",
)


# The nested `params` form uses openpyxl's own spellings; map them onto the
# flat keys so both shapes build the same rule.
_CF_PARAM_ALIASES = {
    "fill": "fill_color", "background": "fill_color", "stopIfTrue": "stop_if_true",
    "showValue": "show_value", "type": "threshold_type", "minLength": "min_length",
    "maxLength": "max_length", "value": "formula", "icon_set": "icon_style",
    "iconSet": "icon_style",
}


def _cf_operator(text) -> str:
    key = str(text).strip().replace("_", "").replace(" ", "").lower()
    op = _CF_COMPARISONS.get(key) or _CF_TEXT_OPERATORS.get(key)
    if not op:
        raise ValueError(
            f"operator '{text}' is not one of: greaterThan, lessThan, between, "
            f"notBetween, equal, notEqual, greaterThanOrEqual, lessThanOrEqual "
            f"(or > < >= <= = !=), containsText, notContains, beginsWith, endsWith"
        )
    return op


def _cf_operand(v) -> str:
    """One cell_is operand as formula text: numbers, references and
    expressions verbatim (a leading '=' stripped — it is invalid inside
    <formula>), bare text quoted, since an unquoted word is a #NAME
    reference in Excel."""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    s = _strip_leading_eq(str(v).strip())
    if not s:
        raise ValueError("an empty operand")
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s
    if s.upper() in ("TRUE", "FALSE"):
        return s.upper()
    try:
        float(s)
        return s
    except ValueError:
        pass
    if any(ch in _CF_EXPR_CHARS for ch in s) or _A1_REF_RE.fullmatch(s):
        return s
    return '"' + s.replace('"', '""') + '"'


def _cf_merge(op: dict) -> dict:
    """Flat rule parameters: the nested `params` form (openpyxl spellings,
    dict fill/font) folded under the top-level keys, which win."""
    flat: dict = {}
    params = op.get("params")
    if params is not None:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        accepted = set(_CF_PARAM_KEYS)
        for k, v in params.items():
            if k == "font":
                if isinstance(v, dict):
                    for fk, fv in v.items():
                        if fk == "color":
                            flat["font_color"] = fv
                        elif fk in ("bold", "italic"):
                            flat[fk] = fv
                        else:
                            raise ValueError(f"params.font: unknown key '{fk}' — accepted: color, bold, italic")
                else:
                    raise ValueError("params.font must be an object {color?, bold?, italic?}")
                continue
            ck = _CF_PARAM_ALIASES.get(k, k)
            if ck == "fill_color" and isinstance(v, dict):
                v = v.get("color") or v.get("fill_color") or v.get("start_color")
            if ck not in accepted:
                raise ValueError(
                    f"params: unknown key '{k}' — accepted: {', '.join(sorted(accepted))}"
                )
            flat[ck] = v
    for k, v in op.items():
        if k not in ("op", "params", "sheet", "range", "rule_type") and v is not None:
            flat[k] = v
    return flat


def _color_scale_rule(p: dict, threshold):
    """A colour-scale rule from the flat parameters; `threshold` checks a
    text threshold the way a rule formula is checked."""
    from openpyxl.formatting.rule import ColorScaleRule

    kw: dict = {}
    colors = p.get("colors")
    if colors is not None:
        if not isinstance(colors, list) or len(colors) not in (2, 3):
            raise ValueError("colors must be [min_hex, max_hex] or [min_hex, mid_hex, max_hex]")
        kw = {"start_type": "min", "start_color": colors[0],
              "end_type": "max", "end_color": colors[-1]}
        if len(colors) == 3:
            kw.update(mid_type="percentile", mid_value=50, mid_color=colors[1])
    for key in ("start_type", "start_value", "start_color", "mid_type", "mid_value",
                "mid_color", "end_type", "end_value", "end_color"):
        if p.get(key) is not None:
            kw[key] = p[key]
    for key in ("start_value", "mid_value", "end_value"):
        if key in kw:
            kw[key] = threshold(kw[key])
    if not kw.get("start_color") or not kw.get("end_color"):
        raise ValueError("color_scale needs colors: [min_hex, max_hex] (or [min, mid, max])")
    kw.setdefault("start_type", "min")
    kw.setdefault("end_type", "max")
    if kw.get("mid_color") and not kw.get("mid_type"):
        kw["mid_type"] = "percentile"
        kw.setdefault("mid_value", 50)
    for key in ("start_color", "mid_color", "end_color"):
        if kw.get(key):
            kw[key] = _xl_color(kw[key])
    return ColorScaleRule(**kw)


_STRING_LITERAL_RE = re.compile(r'"(?:[^"]|"")*"')


def _conditional_format(ws, op: dict, ctx: OpCtx) -> None:
    """Build and add one rule. dxf rules (cell_is / formula) take their look
    ONLY from what was asked — there is no default fill."""
    from openpyxl.formatting.rule import (
        CellIsRule,
        DataBarRule,
        FormulaRule,
        IconSetRule,
    )
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.cell_range import MultiCellRange

    cf_range = str(op["range"]).strip()
    try:
        target = MultiCellRange(cf_range)
    except (ValueError, TypeError):
        raise ValueError(
            f"range '{cf_range}' is not a valid A1 range (e.g. 'B2:B10' or 'B2:B10 D2:D10')"
        ) from None
    raw_type = str(op["rule_type"]).strip().lower().replace("-", "_")
    rule_type = _CF_RULE_ALIASES.get(raw_type.replace("_", ""), raw_type)
    if rule_type not in _CF_RULE_TYPES:
        raise ValueError(
            f"rule_type '{op['rule_type']}' is not one of: {', '.join(_CF_RULE_TYPES)}"
        )
    p = _cf_merge(op)

    fill = font = None
    if p.get("fill_color") is not None:
        color = _xl_color(p["fill_color"])
        fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
    font_kw = {}
    if p.get("font_color") is not None:
        font_kw["color"] = _xl_color(p["font_color"])
    for key in ("bold", "italic"):
        if p.get(key) is not None:
            font_kw[key] = bool(p[key])
    if font_kw:
        font = Font(**font_kw)

    def stored(text: str) -> str:
        """A rule formula in Excel's stored form (bare, no '=')."""
        if _STRING_LITERAL_RE.fullmatch(text):
            return text
        _refuse_unsafe(text, f"{ws.title}!{cf_range}")
        result = normalize(text, ws.parent.sheetnames, bare=True)
        if result.errors:
            raise OpError(Code.BAD_VALUE, result.errors[0], location=f"{ws.title}!{cf_range}")
        for note in result.notes:
            ctx.note(note)
        for warning in result.warnings:
            ctx.warn(warning)
        return result.text

    def threshold(value):
        """A colour-scale, data-bar or icon threshold: a text value can be a
        formula Excel computes, so it passes the same check."""
        return stored(value) if isinstance(value, str) else value

    if rule_type in ("cell_is", "formula") and fill is None and font is None:
        raise ValueError(
            f"a {rule_type} rule has no visible style — pass fill_color and/or "
            f"font_color, bold, italic"
        )

    if rule_type == "cell_is":
        if p.get("operator") is None or p.get("formula") is None:
            raise ValueError(
                "cell_is needs operator (e.g. greaterThan) and formula (the "
                "value to compare with; [low, high] for between)"
            )
        operator = _cf_operator(p["operator"])
        raw = p["formula"]
        operands = [stored(_cf_operand(o)) for o in (raw if isinstance(raw, list) else [raw])]
        if operator in ("between", "notBetween"):
            if len(operands) != 2:
                raise ValueError(f"{operator} needs formula: [low, high]")
        elif len(operands) != 1:
            raise ValueError(f"{operator} takes a single value, got {len(operands)}")
        if operator in _CF_TEXT_EXPR:
            # Rule formulas are relative to the top-left of the range's
            # bounding box (openpyxl keeps the ranges as an unordered set).
            tl = (f"{get_column_letter(min(r.min_col for r in target.ranges))}"
                  f"{min(r.min_row for r in target.ranges)}")
            expr = _CF_TEXT_EXPR[operator].format(t=operands[0], tl=tl)
            rule = FormulaRule(formula=[expr], fill=fill, font=font)
        else:
            rule = CellIsRule(operator=operator, formula=operands, fill=fill, font=font)
    elif rule_type == "formula":
        raw = p.get("formula")
        if raw is None:
            raise ValueError(
                "formula rules need formula: an expression written for the "
                "range's top-left cell, e.g. '$C2>100'"
            )
        formulas = [stored(_strip_leading_eq(str(x).strip()))
                    for x in (raw if isinstance(raw, list) else [raw])]
        if not formulas or not formulas[0]:
            raise ValueError("formula must not be empty")
        rule = FormulaRule(formula=formulas, fill=fill, font=font)
    elif rule_type == "color_scale":
        rule = _color_scale_rule(p, threshold)
    elif rule_type == "data_bar":
        rule = DataBarRule(
            start_type=p.get("start_type") or "min", start_value=threshold(p.get("start_value")),
            end_type=p.get("end_type") or "max", end_value=threshold(p.get("end_value")),
            color=_xl_color(p.get("color") or "638EC6"), showValue=p.get("show_value"),
            minLength=p.get("min_length"), maxLength=p.get("max_length"),
        )
    else:
        style = str(p.get("icon_style") or "3TrafficLights1")
        if style not in _ICON_SETS:
            raise ValueError(f"icon_style '{style}' is not one of: {', '.join(_ICON_SETS)}")
        n = int(style[0])
        values = p.get("values")
        if values is None:
            values = [round(100 * i / n) for i in range(n)]
        if not isinstance(values, list) or len(values) != n:
            raise ValueError(f"icon_style {style} shows {n} icons, so values needs {n} thresholds")
        values = [threshold(v) for v in values]
        rule = IconSetRule(
            icon_style=style, type=p.get("threshold_type") or "percent", values=values,
            showValue=p.get("show_value"), percent=p.get("percent"), reverse=p.get("reverse"),
        )
    if p.get("stop_if_true"):
        rule.stopIfTrue = True
    ws.conditional_formatting.add(cf_range, rule)
    ctx.note(f"{rule_type} rule on {cf_range} on '{ws.title}'")


def _remove_conditional_format(ws, op: dict, ctx: OpCtx) -> None:
    """Drop every rule whose cells intersect `range` (or all of them) and
    rebuild the sheet's list — priorities renumber from 1 in the original
    order."""
    from openpyxl.formatting.formatting import ConditionalFormattingList
    from openpyxl.worksheet.cell_range import MultiCellRange

    target = None
    if op.get("range"):
        try:
            target = MultiCellRange(str(op["range"]).strip())
        except (ValueError, TypeError):
            raise ValueError(f"range '{op['range']}' is not a valid A1 range") from None
    elif not op.get("all"):
        raise ValueError("provide range or all: true")
    kept = ConditionalFormattingList()
    removed = 0
    for cf in ws.conditional_formatting:
        if target is None or _sqref_intersects(cf.sqref, target):
            removed += len(cf.rules)
            continue
        for rule in cf.rules:
            rule.priority = 0
            kept.add(str(cf.sqref), rule)
    ws.conditional_formatting = kept
    if removed == 0:
        raise NoOp(f"no conditional-format rules intersect {op['range']}" if target is not None
                   else f"'{ws.title}' has no conditional-format rules")
    ctx.note(f"{removed} rule(s) removed from '{ws.title}'")
