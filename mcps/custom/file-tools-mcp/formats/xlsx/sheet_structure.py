"""write_xlsx's sheets, rows and columns."""

import re

from formats.xlsx import printing
from formats.xlsx.opkit import _get_sheet, _refuse_unsafe, _sheet_named, _XlsxJob
from formats.xlsx.refshift import (
    Axis,
    Edit,
    EditKind,
    ShiftReport,
    apply_edit,
    check_edit,
    delete_sheet as _cascade_delete_sheet,
    rename_sheet as _cascade_rename_sheet,
    shift_box,
)
from results import Code, NoOp, OpCtx, OpError
from units import to_pt


def _op_create_sheet(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    pos = op.get("position")
    ws = job.wb.create_sheet(title=op["name"], index=pos)
    printing.same_paper(job.wb, ws)


def _record_shift(ctx: OpCtx, label: str, report: ShiftReport) -> None:
    ctx.note(label + report.summary())
    for note in report.notes:
        ctx.note(note)
    for warning in report.warnings():
        ctx.warn(warning)


def _op_delete_sheet(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    name = op["name"]
    if name not in job.wb.sheetnames:
        raise NoOp(f"sheet '{name}' does not exist")
    if len(job.wb.sheetnames) <= 1:
        raise OpError(Code.BAD_VALUE, "a workbook keeps at least one sheet", location=f"sheet '{name}'",
                      hint="Add another sheet first, or clear this one with clear_range.")
    parts = job.original_parts.get(job.wb[name])
    if parts is not None:
        ctx.removed(parts.sheet)
    report = _cascade_delete_sheet(job.wb, name)
    job.touched.pop(name, None)
    _record_shift(ctx, f"delete_sheet '{name}'", report)


def _op_rename_sheet(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    old = op["old_name"]
    new = op["new_name"]
    if old not in job.wb.sheetnames:
        _sheet_named(job.wb, old)
    report = _cascade_rename_sheet(job.wb, job.wb[old], new)
    if old in job.touched:
        job.touched[job.wb[new].title] = job.touched.pop(old)
    if report.counts or report.ref_errors or report.unparsed:
        _record_shift(ctx, f"rename_sheet '{old}' to '{new}'", report)


def _op_copy_sheet(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    source = _sheet_named(job.wb, op["source"])
    # A copy adds the sheet's formulas to the file again: each passes the
    # same check as a formula written by hand.
    for cell in source._cells.values():
        if cell.data_type == "f" and isinstance(cell.value, str):
            _refuse_unsafe(cell.value, f"{source.title}!{cell.coordinate}")
    copied = job.wb.copy_worksheet(source)
    copied.title = op["new_name"]


def _op_protect_sheet(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.protection.sheet = True
    if op.get("password"):
        ws.protection.password = op["password"]
    # Permission flags (True = allowed)
    if op.get("allow_formatting_cells"):
        ws.protection.formatCells = False
    if op.get("allow_formatting_columns"):
        ws.protection.formatColumns = False
    if op.get("allow_formatting_rows"):
        ws.protection.formatRows = False
    if op.get("allow_insert_columns"):
        ws.protection.insertColumns = False
    if op.get("allow_insert_rows"):
        ws.protection.insertRows = False
    if op.get("allow_sort"):
        ws.protection.sort = False
    if op.get("allow_filter"):
        ws.protection.autoFilter = False


def _line_index(value, axis: Axis, key: str) -> int:
    """A 1-based row number, or a column letter or index."""
    from openpyxl.utils import column_index_from_string

    if axis is Axis.COL and isinstance(value, str) and not value.strip().isdigit():
        try:
            return column_index_from_string(value.strip().upper())
        except ValueError:
            raise ValueError(f"{key} '{value}' is not a column letter or number") from None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} '{value}' is not a number") from None


def _structural(job: _XlsxJob, ctx: OpCtx, sheet: str | None, axis: Axis, kind: EditKind,
                at_value, count: int, to_value=None) -> None:
    """insert/delete/move rows or columns, every reference following."""
    ws = _sheet_named(job.wb, sheet)
    key = "row" if axis is Axis.ROW else "column"
    name = f"{kind.value}_{'rows' if axis is Axis.ROW else 'columns'}"
    at = _line_index(at_value, axis, key)
    to = _line_index(to_value, axis, "to") if kind is EditKind.MOVE else 0
    edit = Edit(ws.title, axis, kind, at, count, to)
    try:
        check_edit(job.wb, ws, edit)
    except ValueError as exc:
        raise OpError(Code.BAD_VALUE, str(exc), location=f"sheet '{ws.title}'") from None
    if kind is EditKind.MOVE and to in (at, at + count):
        raise NoOp(f"the {key}s are already there")
    report = apply_edit(job.wb, ws, edit)
    if kind is EditKind.DELETE:
        job.declare_comments_gone(ctx, ws)
    box = job.touched.get(ws.title)
    if box is not None:
        moved = shift_box(edit, box)
        if moved is None:
            job.touched.pop(ws.title)
        else:
            job.touched[ws.title] = moved
    where = str(at) if axis is Axis.ROW else _column_label(at)
    sign = "+" if kind is EditKind.INSERT else "-"
    if kind is EditKind.MOVE:
        dest = str(to) if axis is Axis.ROW else _column_label(to)
        label = f"{name} {where} (x{count}) before {key} {dest} on '{ws.title}'"
    elif axis is Axis.ROW:
        label = f"{name} at row {at} ({sign}{count}) on '{ws.title}'"
    else:
        label = f"{name} at {where} ({sign}{count}) on '{ws.title}'"
    _record_shift(ctx, label, report)


def _column_label(idx: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(idx) if 1 <= idx <= 16384 else str(idx)


def _op_insert_rows(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.ROW, EditKind.INSERT, op["row"], op.get("count", 1))


def _op_insert_columns(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.COL, EditKind.INSERT, op["column"], op.get("count", 1))


def _op_delete_rows(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.ROW, EditKind.DELETE, op["row"], op.get("count", 1))


def _op_delete_columns(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.COL, EditKind.DELETE, op["column"], op.get("count", 1))


def _op_move_rows(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.ROW, EditKind.MOVE, op["row"], op.get("count", 1),
                op["to"])


def _op_move_columns(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    _structural(job, ctx, op.get("sheet"), Axis.COL, EditKind.MOVE, op["column"], op.get("count", 1),
                op["to"])


def _op_set_column_width(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    column = _column_label(_line_index(op["column"], Axis.COL, "column"))
    ws.column_dimensions[column].width = float(op["width"])


def _op_set_row_height(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.row_dimensions[op["row"]].height = to_pt(op["height"], default="pt")


def _column_list(value) -> list[str] | None:
    """Column letters from a list, or from text such as 'A', 'A, C' or
    'A:D'."""
    from openpyxl.utils import column_index_from_string, get_column_letter

    if value is None or isinstance(value, list):
        return value
    letters: list[str] = []
    for part in re.split(r"[,\s]+", value.strip()):
        if not part:
            continue
        if ":" in part:
            first, last = (column_index_from_string(x.strip().upper()) for x in part.split(":", 1))
            letters.extend(get_column_letter(i) for i in range(min(first, last), max(first, last) + 1))
        else:
            letters.append(part.upper())
    return letters


def _op_auto_column_width(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.utils import column_index_from_string, get_column_letter

    ws = _get_sheet(job.wb, op)
    columns = _column_list(op.get("columns"))  # column letters, or None for all
    if columns:
        for col_letter in columns:
            col_idx = column_index_from_string(col_letter.upper())
            max_len = 0
            for row in ws.iter_rows(min_col=col_idx, max_col=col_idx):
                for cell in row:
                    if cell.value is not None:
                        max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter.upper()].width = max(max_len + 2, 8)
    else:
        for col_cells in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col_cells[0].column)
            for cell in col_cells:
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            if max_len > 0:
                ws.column_dimensions[col_letter].width = max(max_len + 2, 8)


def _op_freeze_panes(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.freeze_panes = op["cell"]
