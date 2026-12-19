"""write_xlsx's cell formatting."""

from copy import copy
from typing import Any

from formats.xlsx import values
from formats.xlsx.cell_coercion import _resolve_number_format
from formats.xlsx.opkit import _get_sheet, _xl_color, _XlsxJob
from results import OpCtx

_BORDER_SIDES = ("left", "right", "top", "bottom")


# The border styles Excel draws, by their lower-case names.
_BORDER_STYLES = {name.lower(): name for name in (
    "thin", "medium", "thick", "dashed", "dotted", "double", "hair", "dashDot", "dashDotDot",
    "mediumDashed", "mediumDashDot", "mediumDashDotDot", "slantDashDot")}


_THIN = "thin"


_UNLOCKED = "unlocked"


_flag = values.to_flag


def _border_word(word: str) -> str | None:
    """The style a border given as one word draws on every side: a style
    name, the thin default for an on word or any other word (as a truthy
    value always drew), None for an off word."""
    folded = word.strip().lower()
    if folded in _BORDER_STYLES:
        return _BORDER_STYLES[folded]
    return _THIN if values.to_flag(word) else None


def _merged(current, changes: dict):
    """A copy of a cell's Font/Alignment/Protection/Border with only
    `changes` applied: set_style edits what it is given and keeps the rest
    (a bold on a styled cell must not reset its name, size and colour)."""
    new = copy(current)
    for key, value in changes.items():
        if not hasattr(new, key):
            raise ValueError(f"'{key}' is not a {type(current).__name__.lower()} property")
        setattr(new, key, value)
    return new


def _border_changes(border_val) -> dict:
    """The sides one set_style border value sets. No side named true draws
    every side not named false (the default box); once a side is named
    true, sides left unnamed keep what the cell has."""
    from openpyxl.styles import Side

    if isinstance(border_val, str):
        style = _border_word(border_val)
        side = Side(style=style) if style else Side()
        return {name: side for name in _BORDER_SIDES}
    if not isinstance(border_val, dict):
        side = Side(style=_THIN) if _flag(border_val) else Side()
        return {name: side for name in _BORDER_SIDES}
    bstyle = border_val.get("style", "thin")
    side = Side(style=bstyle, color=_xl_color(border_val.get("color", "000000")))
    named = {name: _flag(border_val[name]) for name in _BORDER_SIDES if name in border_val}
    any_true = any(named.values())
    changes = {}
    for name in _BORDER_SIDES:
        if name in named:
            changes[name] = side if named[name] else Side()
        elif not any_true:
            changes[name] = side
    return changes


def _op_set_style(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.styles import PatternFill
    from openpyxl.styles.cell_style import StyleArray
    from openpyxl.utils import range_boundaries

    ws = _get_sheet(job.wb, op)
    min_c, min_r, max_c, max_r = range_boundaries(op["range"])

    # Font
    font_kw: dict = {}
    if op.get("bold") is not None:
        font_kw["bold"] = op["bold"]
    if op.get("italic") is not None:
        font_kw["italic"] = op["italic"]
    if op.get("underline") is not None:
        val = op["underline"]
        if val is True or (isinstance(val, str) and val.strip().lower() in values.ON_WORDS):
            font_kw["underline"] = "single"
        elif not _flag(val):
            font_kw["underline"] = None
        else:
            font_kw["underline"] = str(val)
    if op.get("strikethrough") is not None:
        font_kw["strike"] = _flag(op["strikethrough"])
    if op.get("font_size"):
        font_kw["size"] = float(op["font_size"])
    fc = op.get("font_color")
    if fc:
        font_kw["color"] = _xl_color(fc)
    if op.get("font_name"):
        font_kw["name"] = op["font_name"]
        # A theme-scheme font takes its face from the theme, so a named face
        # would be ignored while the scheme stays.
        font_kw["scheme"] = None

    # Fill
    fill = None
    fill_val = op.get("fill_color")
    if fill_val:
        fc_str = _xl_color(fill_val)
        fill = PatternFill(start_color=fc_str, end_color=fc_str, fill_type="solid")

    # Alignment
    align_kw: dict = {}
    align_val = op.get("alignment")
    wrap = op.get("wrap_text")
    rotation = op.get("text_rotation")
    if isinstance(align_val, dict):
        align_kw = {
            "horizontal": align_val.get("horizontal"),
            "vertical": align_val.get("vertical"),
            "wrap_text": align_val.get("wrap_text", wrap),
            "text_rotation": align_val.get("text_rotation", rotation),
            "indent": align_val.get("indent"),
        }
        align_kw = {k: v for k, v in align_kw.items() if v is not None}
    else:
        if align_val:
            align_kw["horizontal"] = str(align_val)
        if wrap is not None:
            align_kw["wrap_text"] = wrap
        if rotation is not None:
            align_kw["text_rotation"] = rotation

    # Border
    border_kw = _border_changes(op["border"]) if op.get("border") is not None else {}
    border = op.get("border")
    if isinstance(border, str) and border.strip().lower() not in (
            *_BORDER_STYLES, *values.ON_WORDS, *values.OFF_WORDS):
        ctx.note(f"border '{border}' is not a style name, so a thin box was drawn")

    # Number format — named preset or raw Excel code
    nf = op.get("number_format")
    if nf:
        nf = _resolve_number_format(nf)

    # Protection
    prot_kw: dict = {}
    if op.get("protection") is not None:
        pv = op["protection"]
        if isinstance(pv, dict):
            prot_kw = {k: pv[k] for k in ("locked", "hidden") if k in pv}
        elif isinstance(pv, str) and pv.strip().lower() == _UNLOCKED:
            prot_kw = {"locked": False}
        else:
            prot_kw = {"locked": _flag(pv)}

    # One merged object per distinct existing style, keyed by the style
    # indexes (reading cell.style_id would register a style as a side
    # effect), so a large range costs a copy per distinct look.
    fonts: dict[int, Any] = {}
    aligns: dict[int, Any] = {}
    borders: dict[int, Any] = {}
    prots: dict[int, Any] = {}
    for row in ws.iter_rows(
        min_row=min_r, max_row=max_r,
        min_col=min_c, max_col=max_c,
    ):
        for cell in row:
            style = cell._style
            if style is None:
                # An unstyled cell's array is made on first style access.
                style = cell._style = StyleArray()
            if font_kw:
                if style.fontId not in fonts:
                    fonts[style.fontId] = _merged(cell.font, font_kw)
                cell.font = fonts[style.fontId]
            if fill:
                cell.fill = fill
            if align_kw:
                if style.alignmentId not in aligns:
                    aligns[style.alignmentId] = _merged(cell.alignment, align_kw)
                cell.alignment = aligns[style.alignmentId]
            if border_kw:
                if style.borderId not in borders:
                    borders[style.borderId] = _merged(cell.border, border_kw)
                cell.border = borders[style.borderId]
            if nf:
                cell.number_format = nf
            if prot_kw:
                if style.protectionId not in prots:
                    prots[style.protectionId] = _merged(cell.protection, prot_kw)
                cell.protection = prots[style.protectionId]
