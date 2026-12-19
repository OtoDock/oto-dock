"""write_xlsx's shared pieces: colours, sheet lookups, formula storage and the job."""

import re
from dataclasses import dataclass, field
from typing import Any

from colors import parse_color
from formats.xlsx.formulas import normalize, parens_balanced, unsafe_functions
from formats.xlsx.package import SheetParts
from results import Code, OpCtx, OpError

# openpyxl's theme colour indexes (the first two pairs are swapped against
# the order of the theme's colour scheme).
_XL_THEME_INDEX = {
    "lt1": 0, "dk1": 1, "lt2": 2, "dk2": 3, "accent1": 4, "accent2": 5, "accent3": 6,
    "accent4": 7, "accent5": 8, "accent6": 9, "hlink": 10, "folHlink": 11,
}


def _xl_color(value):
    """A colour for openpyxl: 'AARRGGBB' (8-digit hex is ARGB here), or a
    theme Color with its tint (a shade is a negative tint)."""
    color = parse_color(value, argb=True)
    if color.theme is None:
        return color.argb
    from openpyxl.styles.colors import Color

    tint = color.tint if color.tint is not None else -(color.shade or 0.0)
    return Color(theme=_XL_THEME_INDEX[color.theme], tint=tint)


def _get_sheet(wb, op: dict):
    """Get worksheet from operation, defaulting to first sheet."""
    return _sheet_named(wb, op.get("sheet"))


def _sheet_named(wb, name: str | None):
    """A worksheet by name, the first one when no name is given."""
    if name is None:
        return wb[wb.sheetnames[0]]
    if name not in wb.sheetnames:
        raise OpError(Code.NOT_FOUND, f"sheet '{name}' does not exist", location=f"sheet '{name}'",
                      hint=f"The sheets are: {', '.join(wb.sheetnames)}.")
    return wb[name]


def _strip_leading_eq(s: str) -> str:
    """openpyxl serializes formula1/attr_text verbatim into the XML, where a
    leading '=' is invalid ST_Formula — but agents habitually write '=Name'."""
    return s[1:] if s.startswith("=") else s


# A single-item list value is a reference only on an explicit '=' or a
# full-string sheet-qualified range — a bare contains('!') test would turn
# the literal ["Yes!"] into a broken reference.
_SHEET_RANGE_RE = re.compile(
    r"(?:'(?:[^']|'')+'|[^\W\d][\w.]*)!"
    r"\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?"
)


# Typo-guard candidate shapes: only identifier-shaped references are checked
# against the workbook's defined names — 'B2' is a valid relative cell
# reference, not a name typo, and anything with '(' is a function call.
_BARE_NAME_RE = re.compile(r"[^\W\d][\w.]*")


_A1_REF_RE = re.compile(r"[A-Za-z]{1,3}\d+")


def _sqref_intersects(sqref_a, sqref_b) -> bool:
    """True when any member range of one MultiCellRange overlaps any member
    of the other. Plain min/max bounds arithmetic — DV sqrefs are sheet-local
    (title-less), so CellRange's title-aware set ops don't apply."""
    for a in sqref_a.ranges:
        for b in sqref_b.ranges:
            if (
                a.min_col <= b.max_col and b.min_col <= a.max_col
                and a.min_row <= b.max_row and b.min_row <= a.max_row
            ):
                return True
    return False


def _validate_formula(formula: str) -> str | None:
    """Validate a formula as the caller wrote it. Returns error string or
    None if valid."""
    if not parens_balanced(formula):
        return "Unbalanced parentheses in formula"
    return None


def _refuse_unsafe(text: str, where: str) -> None:
    """Every formula an operation stores passes here first, as the caller
    wrote it."""
    names = unsafe_functions(text)
    if not names:
        return
    what = ("a DDE link (app|topic!item)" if names[0] == "DDE" and "|" in text
            else f"the blocked function '{names[0]}'")
    raise OpError(Code.BAD_VALUE, f"the formula contains {what}, which reaches the network or runs a "
                  "program, so it is not written", location=where,
                  hint="Write the values themselves, or use functions that read the workbook only.")


def _table_at(ws, row: int, col: int) -> str | None:
    """The name of the table holding a cell, for a bare [@Column]."""
    from openpyxl.worksheet.cell_range import CellRange

    for table in ws.tables.values():
        rng = CellRange(table.ref)
        if rng.min_row <= row <= rng.max_row and rng.min_col <= col <= rng.max_col:
            return table.displayName
    return None


def _store_formula(job: "_XlsxJob", ctx: OpCtx, ws, cell, text: str) -> str:
    """`text` in Excel's stored form, its notes and warnings recorded, and
    the cell kept for the end-of-batch sheet-name check."""
    where = f"{ws.title}!{cell.coordinate}"
    _refuse_unsafe(text, where)
    result = normalize(text, job.wb.sheetnames, table=_table_at(ws, cell.row, cell.column))
    if result.errors:
        raise OpError(Code.BAD_VALUE, result.errors[0], location=where)
    for note in result.notes:
        ctx.note(f"{where}: {note}")
    for warning in result.warnings:
        ctx.warn(f"{where}: {warning}")
    job.formula_cells.append((ctx.index, ctx.op, ws, cell))
    return result.text


def _stored_bare(job: "_XlsxJob", ctx: OpCtx, text: str, where: str) -> str:
    """A formula stored without '=' (validation, conditional format, name)."""
    _refuse_unsafe(text, where)
    result = normalize(text, job.wb.sheetnames, bare=True)
    if result.errors:
        raise OpError(Code.BAD_VALUE, result.errors[0], location=where)
    for note in result.notes:
        ctx.note(f"{where}: {note}")
    for warning in result.warnings:
        ctx.warn(f"{where}: {warning}")
    return result.text


@dataclass
class _XlsxJob:
    """What one write_xlsx call's operations share: the workbook, the call's
    work folder (equation pictures live there until the save), the readback
    boxes, and what the end-of-batch checks look at."""
    wb: Any
    work_dir: str = ""
    # Bounding box of value-writing ops per sheet, for the readback grid.
    touched: dict[str, list[int]] = field(default_factory=dict)
    # (op index, formula1) of list validations added by reference: checked
    # against the defined names after every op ran, so op order does not
    # matter.
    dv_name_refs: list[tuple[int, str]] = field(default_factory=list)
    formula_cells: list[tuple[int, str, Any, Any]] = field(default_factory=list)
    # Each loaded sheet's own parts as the original file names them, so an
    # operation that removes one can say so to the loss check.
    original_parts: dict[Any, SheetParts] = field(default_factory=dict)
    # What the save simplifies or drops (formats/xlsx/loss.py), said once
    # the batch ran.
    loss_warnings: list[str] = field(default_factory=list)

    def declare_comments_gone(self, ctx: OpCtx, ws) -> None:
        """Declare a sheet's original comments part (and the drawing that
        showed them) removed once the sheet holds no comment."""
        parts = self.original_parts.get(ws)
        if parts is None or parts.comments is None:
            return
        if any(getattr(cell, "comment", None) is not None for cell in ws._cells.values()):
            return
        ctx.removed(parts.comments)
        if parts.vml:
            ctx.removed(parts.vml)

    def sheet(self, name: str | None):
        """A worksheet by name, the first one when no name is given."""
        return _sheet_named(self.wb, name)

    def touch(self, ws, row1: int, col1: int, row2: int | None = None, col2: int | None = None):
        row2 = row2 if row2 is not None else row1
        col2 = col2 if col2 is not None else col1
        box = self.touched.setdefault(ws.title, [row1, col1, row2, col2])
        box[0] = min(box[0], row1)
        box[1] = min(box[1], col1)
        box[2] = max(box[2], row2)
        box[3] = max(box[3], col2)
