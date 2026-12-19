"""write_xlsx's cell writes: values, formulas, merges, clears and copies."""

from copy import copy

from formats.xlsx.cell_coercion import (
    _coerce_cell_value,
    _flush_coercion,
    _set_coerced,
    _tally_coercion,
)
from formats.xlsx.opkit import (
    _get_sheet,
    _sheet_named,
    _store_formula,
    _validate_formula,
    _XlsxJob,
)
from formats.xlsx.read import _parse_cell_ref
from formats.xlsx.refs import rewrite_refs
from formats.xlsx.refshift import copy_ref
from results import Code, OpCtx, OpError


def _op_write_cells(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.utils import get_column_letter

    ws = _get_sheet(job.wb, op)
    tally = {"converted": 0, "warned": {}}
    # Format 1: individual cells
    cells_list = op.get("cells")
    if cells_list and isinstance(cells_list, list):
        for c in cells_list:
            ref = c.get("cell", "")
            if ref:
                raw = c.get("value", "")
                as_text = c.get("type") == "text"
                if (isinstance(raw, str) and raw.startswith("=")
                        and not as_text and len(raw) > 1):
                    raw = _store_formula(job, ctx, ws, ws[ref], raw)
                val, kind = _coerce_cell_value(raw, c.get("type"))
                kind = _set_coerced(
                    ws[ref], val, kind, c.get("format"),
                    raw=c.get("value"),
                )
                if as_text and isinstance(val, str):
                    # openpyxl makes any string that starts with '=' a
                    # formula; type text says it is not one.
                    ws[ref].data_type = "s"
                if kind is not None:
                    _tally_coercion(tally, kind, c.get("value"), ref)
                try:
                    col, row = _parse_cell_ref(ref)
                    job.touch(ws, row, col)
                except ValueError:
                    pass
    else:
        # Format 2: 2D array (no per-cell type here; strict ISO only)
        start = op.get("start_cell", "A1")
        data = op.get("data", [])
        start_col, start_row = _parse_cell_ref(start)
        n_cols = 0
        for ri, row in enumerate(data):
            n_cols = max(n_cols, len(row))
            for ci, val in enumerate(row):
                if isinstance(val, str) and val.startswith("=") and len(val) > 1:
                    val = _store_formula(
                        job, ctx, ws, ws.cell(row=start_row + ri, column=start_col + ci), val,
                    )
                cval, kind = _coerce_cell_value(val)
                if kind is None:
                    ws.cell(
                        row=start_row + ri,
                        column=start_col + ci,
                        value=cval,
                    )
                else:
                    kind = _set_coerced(
                        ws.cell(row=start_row + ri, column=start_col + ci),
                        cval, kind, raw=val,
                    )
                    _tally_coercion(
                        tally, kind, val,
                        f"{get_column_letter(start_col + ci)}"
                        f"{start_row + ri}",
                    )
        if data and n_cols:
            job.touch(ws, start_row, start_col,
                   start_row + len(data) - 1, start_col + n_cols - 1)
    _flush_coercion(tally, ctx, ws.title)


def _op_set_formula(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    formula = op["formula"]
    if not formula.startswith("="):
        formula = "=" + formula
    err = _validate_formula(formula)
    if err:
        raise OpError(Code.BAD_VALUE, err, location=f"{ws.title}!{op['cell']}")
    cell = ws[op["cell"]]
    cell.value = _store_formula(job, ctx, ws, cell, formula)
    try:
        col, row = _parse_cell_ref(op["cell"])
        job.touch(ws, row, col)
    except ValueError:
        pass


def _op_merge_cells(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.merge_cells(op["range"])


def _op_unmerge_cells(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.unmerge_cells(op["range"])


def _op_clear_range(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.styles.cell_style import StyleArray
    from openpyxl.utils import range_boundaries

    ws = _get_sheet(job.wb, op)
    min_c, min_r, max_c, max_r = range_boundaries(op["range"])
    clear_styles = op.get("clear_styles", False)
    for row in ws.iter_rows(
        min_row=min_r, max_row=max_r,
        min_col=min_c, max_col=max_c,
    ):
        for cell in row:
            cell.value = None
            if clear_styles:
                # The workbook's own default style: a bare Font() has no
                # name or size, and LibreOffice draws it in a serif face.
                cell._style = StyleArray()


_FORMULAS_ADJUST = "adjust"


_FORMULAS_VERBATIM = "verbatim"


def _op_copy_range(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.utils import get_column_letter, range_boundaries

    ws_src = _get_sheet(job.wb, op)
    ws_dst = _sheet_named(job.wb, op["target_sheet"]) if op.get("target_sheet") else ws_src
    mode = op.get("formulas", _FORMULAS_ADJUST)
    if mode not in (_FORMULAS_ADJUST, _FORMULAS_VERBATIM):
        raise OpError(Code.BAD_VALUE, f"formulas '{mode}' is not '{_FORMULAS_ADJUST}' or '{_FORMULAS_VERBATIM}'")
    src_min_col, src_min_row, src_max_col, src_max_row = range_boundaries(op["source_range"])
    tgt_col, tgt_row = _parse_cell_ref(op["target_start"])
    dcol, drow = tgt_col - src_min_col, tgt_row - src_min_row
    # Read the whole source before writing: the target may overlap it.
    snapshot = []
    for row_off in range(src_max_row - src_min_row + 1):
        for col_off in range(src_max_col - src_min_col + 1):
            src_cell = ws_src.cell(row=src_min_row + row_off, column=src_min_col + col_off)
            style = None
            if src_cell.has_style:
                style = (copy(src_cell.font), copy(src_cell.border), copy(src_cell.fill),
                         src_cell.number_format, copy(src_cell.alignment), copy(src_cell.protection))
            snapshot.append((row_off, col_off, src_cell.value, src_cell.data_type, style))
    kept: list[str] = []
    for row_off, col_off, value, data_type, style in snapshot:
        dst_cell = ws_dst.cell(row=tgt_row + row_off, column=tgt_col + col_off)
        if data_type == "f" and isinstance(value, str):
            if mode == _FORMULAS_ADJUST:
                # Excel's copy rule: relative references move with the cell,
                # $-anchored ones stay, one pushed off the sheet is #REF!.
                moved = rewrite_refs(value, lambda ref: copy_ref(ref, dcol, drow))
                if moved is None:
                    kept.append(dst_cell.coordinate)
                else:
                    value = moved
            value = _store_formula(job, ctx, ws_dst, dst_cell, value)
        dst_cell.value = value
        if style is not None:
            (dst_cell.font, dst_cell.border, dst_cell.fill, dst_cell.number_format,
             dst_cell.alignment, dst_cell.protection) = style
    if kept:
        ctx.warn(f"{len(kept)} formula(s) could not be read, so they were copied as they were "
                 f"(e.g. {kept[0]}); check their references")
    job.touch(ws_dst, tgt_row, tgt_col,
              tgt_row + (src_max_row - src_min_row),
              tgt_col + (src_max_col - src_min_col))
    ctx.note(f"copied to {get_column_letter(tgt_col)}{tgt_row} on '{ws_dst.title}'"
             + ("" if mode == _FORMULAS_VERBATIM else "; relative references in formulas moved with the cells"))
