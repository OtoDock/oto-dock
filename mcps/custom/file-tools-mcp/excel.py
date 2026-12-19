"""Excel (XLSX) for the file-tools MCP: write_xlsx's tool handler, catalogue
and write core, with the operations' handlers in formats.xlsx, and read_xlsx,
whose reader lives in formats.xlsx.read."""

import functools
import io
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from batch import Rendered, WriteCall, discard_deferred, handle_write_call
from catalog import Catalog, KeySpec, OpSpec
from checks import collect_baseline
from formats.xlsx import (
    annotations,
    computed,
    csv_import,
    guard,
    inventory,
    loss,
    printing,
    recalc,
    values,
)
from formats.xlsx.cell_coercion import (  # noqa: F401
    _AMBIGUOUS_DATE_RE,
    _AUTO_DISPLAY,
    _COERCE_WARN_TEXT,
    _ISO_DATE_RE,
    _ISO_DATETIME_RE,
    _ISO_TIME_RE,
    _ISO_TZ_RE,
    _NUMBER_FORMAT_PRESETS,
    _TEMPORAL_KINDS,
    _auto_display_format,
    _coerce_cell_value,
    _flush_coercion,
    _resolve_number_format,
    _set_coerced,
    _tally_coercion,
)
from formats.xlsx.cell_style import (  # noqa: F401
    _BORDER_SIDES,
    _BORDER_STYLES,
    _THIN,
    _UNLOCKED,
    _border_changes,
    _border_word,
    _flag,
    _merged,
    _op_set_style,
)
from formats.xlsx.cell_writes import (  # noqa: F401
    _FORMULAS_ADJUST,
    _FORMULAS_VERBATIM,
    _op_clear_range,
    _op_copy_range,
    _op_merge_cells,
    _op_set_formula,
    _op_unmerge_cells,
    _op_write_cells,
)
from formats.xlsx.conditional_formats import (  # noqa: F401
    _CF_COMPARISONS,
    _CF_EXPR_CHARS,
    _CF_PARAM_ALIASES,
    _CF_PARAM_KEYS,
    _CF_RULE_ALIASES,
    _CF_RULE_TYPES,
    _CF_TEXT_EXPR,
    _CF_TEXT_OPERATORS,
    _ICON_SETS,
    _STRING_LITERAL_RE,
    _cf_merge,
    _cf_operand,
    _cf_operator,
    _color_scale_rule,
    _conditional_format,
    _remove_conditional_format,
)
from formats.xlsx.drawings import (  # noqa: F401
    _CHART_KIND_ALIASES,
    _CHART_KINDS,
    _IMAGE_MAX_BYTES,
    _LEGEND_OFF,
    _LEGEND_POSITIONS,
    _SHEET_QUALIFIED_RE,
    _add_chart,
    _chart_kind,
    _chart_with_series,
    _entries_from_data_range,
    _entries_from_series,
    _free_row,
    _op_add_chart,
    _op_add_equation,
    _op_add_image,
    _parse_anchor,
    _parse_ref_range,
    _series_length,
    _series_specs,
    _style_chart,
)
from formats.xlsx.formulas import (
    quote_sheet_names,
)
from formats.xlsx.opkit import (  # noqa: F401
    _A1_REF_RE,
    _BARE_NAME_RE,
    _SHEET_RANGE_RE,
    _XL_THEME_INDEX,
    _get_sheet,
    _refuse_unsafe,
    _sheet_named,
    _sqref_intersects,
    _store_formula,
    _stored_bare,
    _strip_leading_eq,
    _table_at,
    _validate_formula,
    _xl_color,
    _XlsxJob,
)
from formats.xlsx.package import (
    MacroParts,
    check_readable,
    finish_package,
    is_template,
    keeps_vba,
    needs_package_pass,
    read_macro_parts,
    sheet_parts,
)
from formats.xlsx.range_features import (  # noqa: F401
    _DV_TYPE_ALIASES,
    _DV_TYPES,
    _LIST_VALIDATION,
    _dv_bound,
    _dv_operator,
    _dv_type,
    _op_add_data_validation,
    _op_auto_filter,
    _op_conditional_format,
    _op_create_table,
    _op_define_name,
    _op_remove_conditional_format,
    _op_remove_data_validation,
    _table_headers,
)
from formats.xlsx.read import (
    _equation_latex,
    _escape_cell,
    _grid_lines,
    _preflight_density,
    read_xlsx as read_xlsx,
)
from formats.xlsx.sheet_structure import (  # noqa: F401
    _column_label,
    _column_list,
    _line_index,
    _op_auto_column_width,
    _op_copy_sheet,
    _op_create_sheet,
    _op_delete_columns,
    _op_delete_rows,
    _op_delete_sheet,
    _op_freeze_panes,
    _op_insert_columns,
    _op_insert_rows,
    _op_move_columns,
    _op_move_rows,
    _op_protect_sheet,
    _op_rename_sheet,
    _op_set_column_width,
    _op_set_row_height,
    _record_shift,
    _structural,
)
from formats.xlsx.values import flag_key
from results import Code, NoOp, OpError, Staged, WriteReport
from shared import _WRITE_OP_ADVICE, logger

# ---------------------------------------------------------------------------
# Write — operation catalogue helpers
# ---------------------------------------------------------------------------
# The catalogue itself (CATALOG, at the end of the module) is built from the
# handlers; it is write_xlsx's dispatch table, key validation and help.

_NUMBER_FORMAT_HELP = (
    "number_format / format: preset (date, date-iso, datetime, time, "
    "percent, number, integer, currency, currency:usd, currency:gbp, text) "
    "or a raw Excel format code"
)


_CLASS_REPR_RE = re.compile(r"<class '(?:[\w.]+\.)?(\w+)'>")
_UNEXPECTED_KW_RE = re.compile(r"unexpected keyword argument '(\w+)'")


def _friendly_error(exc: BaseException) -> str:
    """Per-op failure text without library internals: openpyxl's class
    reprs and Python's keyword-argument phrasing meant nothing to a caller."""
    if isinstance(exc, KeyError) and exc.args:
        return f"missing key {exc.args[0]!r}"
    text = str(exc) or exc.__class__.__name__
    m = _UNEXPECTED_KW_RE.search(text)
    if m:
        return f"unknown parameter '{m.group(1)}'"
    return _CLASS_REPR_RE.sub(r"\1", text)


# ---------------------------------------------------------------------------
# Write — the batch's last step
# ---------------------------------------------------------------------------


def _quote_late_sheets(job) -> None:
    """After the batch: quote, in the formulas it wrote, the names of
    sheets created later in it. A formula naming a missing sheet is the
    broken_ref check's to report, on the saved file."""
    sheets = job.wb.sheetnames
    for _idx, _ot, ws, cell in job.formula_cells:
        if ws.title not in sheets or ws._cells.get((cell.row, cell.column)) is not cell:
            continue
        value = cell.value
        if isinstance(value, str) and value.startswith("="):
            quoted, _ = quote_sheet_names(value, sheets)
            if quoted != value:
                cell.value = quoted


# ---------------------------------------------------------------------------
# Write — main handler
# ---------------------------------------------------------------------------


KIND = "Workbook"
FMT = "xlsx"


async def handle_write_xlsx(args: dict) -> str:
    """Create or modify an Excel workbook with batched operations: the
    batch checked before any work, applied in a bounded worker (a full-DOM
    load of an existing workbook is the allocation profile that took the
    read path down), saved only when every operation worked (or with
    best_effort), previewed only when saved. A batch that leaves formulas
    in the workbook is recalculated in between, and the values are saved
    beside the formulas."""
    return await handle_write_call(args, CATALOG, _write_xlsx_core, kind=KIND, advice=_WRITE_OP_ADVICE,
                                   carry=("allow_loss",), render=computed.render, finish=_finish_xlsx)


# ---------------------------------------------------------------------------
# Write — the core
# ---------------------------------------------------------------------------


def _finalize(job: _XlsxJob, outcome) -> list[str]:
    """The batch-level checks: list validations naming no defined name.
    Formulas and charts naming a missing sheet are the broken_ref check's."""
    wb = job.wb
    warnings: list[str] = []
    # A list validation referencing a defined name that exists nowhere in
    # the workbook renders as a dead dropdown with no error anywhere. Excel
    # names are case-insensitive: compare casefolded.
    if job.dv_name_refs:
        known = {str(n).casefold() for n in wb.defined_names}
        for ws_named in wb.worksheets:
            known |= {str(n).casefold() for n in ws_named.defined_names}
        for op_idx, ref in job.dv_name_refs:
            if "(" in ref or not _BARE_NAME_RE.fullmatch(ref) or _A1_REF_RE.fullmatch(ref):
                continue
            if ref.casefold() not in known:
                warnings.append(
                    f"op #{op_idx} add_data_validation: the list references '{ref}' but no "
                    f"defined name in the workbook matches it, so the dropdown will be empty"
                )
    _quote_late_sheets(job)
    return warnings + _table_headers(wb) + job.loss_warnings


def _readback(job: _XlsxJob, marks: list | None = None) -> str:
    """A coordinate-labeled grid of each touched range, so the agent sees at
    once whether values landed in the intended cells. Values come from the
    in-memory workbook: a data-only re-read of a file openpyxl just wrote
    would show every formula blank. With ``marks``, each formula cell is
    followed by a marker worker B replaces with its computed value."""
    from openpyxl.utils import get_column_letter

    wb = job.wb
    blocks: list[str] = []
    readback_rows_cap, readback_cols_cap = 15, 10
    for sheet_name, (r1, c1, r2, c2) in job.touched.items():
        if sheet_name not in wb.sheetnames:
            continue  # sheet renamed/deleted after the write
        ws = wb[sheet_name]
        n_rows = min(r2 - r1 + 1, readback_rows_cap)
        n_cols = min(c2 - c1 + 1, readback_cols_cap)

        def cell_text(r: int, c: int, ws=ws) -> str:
            cell_obj = ws.cell(row=r, column=c)
            if cell_obj.value is None:
                # An equation cell has no value — show a placeholder so the
                # model doesn't read a successful add_equation as a failed
                # write and retry it.
                try:
                    cm = cell_obj.comment
                except Exception:  # noqa: BLE001  # openpyxl on a user's workbook raises anything from its parser
                    cm = None
                if cm is not None and _equation_latex(cm.text or "") is not None:
                    return "[equation]"
            if marks is not None and cell_obj.data_type == "f":
                code = cell_obj.number_format
                marks.append((ws.title, cell_obj.coordinate, None if code == "General" else code))
                return _escape_cell(cell_obj.value) + f"\x00{len(marks) - 1}\x00"
            return computed.constant_text(cell_obj.value, cell_obj.number_format)

        span = f"{get_column_letter(c1)}{r1}:{get_column_letter(c2)}{r2}"
        header = f"Readback — verify placement — {sheet_name}!{span}"
        if n_rows < r2 - r1 + 1 or n_cols < c2 - c1 + 1:
            header += f" (showing first {n_rows} row(s) × {n_cols} column(s))"
        blocks.append(header + ":\n" + "\n".join(_grid_lines(cell_text, r1, c1, n_rows, n_cols)))
    return "\n\n".join(blocks)


def _unsafe_refusal(call: WriteCall, found: list[tuple[str, list[str]]]) -> str:
    """The answer when the backstop finds a formula no operation's own
    check refused: the whole batch is refused, best_effort or not."""
    from shared import _to_agents_relative

    state = "is unchanged" if call.existed else "was not created"
    return "\n".join([
        f"Nothing saved: {_to_agents_relative(call.path)} {state}. The batch would store a "
        "formula that reaches the network or runs a program (listed below), so none of it was "
        "saved. Write the values themselves, or use functions that read the workbook only.",
        "Failed:",
        *guard.refusal_lines(found),
    ])


def _write_xlsx_core(call: WriteCall) -> Staged | WriteReport:
    """Worker A: load (or start blank), apply the batch, then commit at
    once when the workbook holds no formula, or stage the save for the
    recalculation and worker B. An existing workbook is opened once
    (``shared.safe_open_read``: beneath the mount, no link followed) and
    every pass over the original reads that one handle."""
    from openpyxl.reader.excel import SUPPORTED_FORMATS

    import shared

    if not call.edit_existing:
        name = Path(call.path)
        if name.suffix.lower() not in SUPPORTED_FORMATS:
            # The file would be a workbook under another kind's name, which
            # Excel refuses to open.
            return call.nothing_saved(f"write_xlsx makes Excel workbooks, and {name.name} is not a workbook's "
                                      f"name. Save it as {name.stem}.xlsx.")
        return _write_xlsx(call, None)
    # openpyxl judges a name's suffix and skips that for a file object.
    if Path(call.path).suffix.lower() not in SUPPORTED_FORMATS:
        raise ValueError(f"{Path(call.path).name} is not a workbook write_xlsx edits: it edits "
                         f"{', '.join(SUPPORTED_FORMATS)} files")
    with shared.safe_open_read(call.path) as src:
        return _write_xlsx(call, src)


def _write_xlsx(call: WriteCall, src: Any) -> Staged | WriteReport:
    from openpyxl import Workbook, load_workbook

    path = call.path
    macro_parts: MacroParts | None = None
    losses: list[loss.Loss] = loss.scan(path, src) if call.edit_existing else []
    allow_loss = values.to_flag(call.extra.get("allow_loss", False))
    if loss.final(losses):
        from shared import _to_agents_relative

        return WriteReport(loss.final_refusal(_to_agents_relative(path), loss.final(losses)), False, [])
    if loss.refused(losses) and not allow_loss:
        from shared import _to_agents_relative

        return WriteReport(loss.refusal(_to_agents_relative(path), call.existed, loss.refused(losses)), False, [])
    baseline = collect_baseline(FMT, path=path, create_new=call.create_new,
                                check_modules=call.check_modules)
    if call.edit_existing:
        # Charts, images and comments all survive the load+save round trip
        # on the pinned openpyxl (charts are re-read from xl/charts and
        # rewritten with their anchors and series).
        check_readable(src)
        keep_vba = keeps_vba(path)
        _preflight_density(
            src, "edit",
            extra_bytes=os.fstat(src.fileno()).st_size if keep_vba else 0,
        )
        src.seek(0)
        wb = load_workbook(src, keep_vba=keep_vba)
        if keep_vba:
            macro_parts = read_macro_parts(src)
        by_title = sheet_parts(src)
    else:
        wb = Workbook()
    wb.template = is_template(path)
    job = _XlsxJob(wb, work_dir=call.work_dir, loss_warnings=loss.warnings(losses, allowed=allow_loss))
    if call.edit_existing:
        job.original_parts = {ws: by_title[ws.title] for ws in wb.worksheets if ws.title in by_title}
    before = guard.snapshot(wb)
    cells_before = computed.cell_values(wb) if call.edit_existing else None
    names_before = computed.names_of(wb) if cells_before is not None else {}
    try:
        outcome = call.run(CATALOG, job, finalize=_finalize)
        outcome.removed.extend(loss.declared(losses, allowed=allow_loss))
        if not call.edit_existing:
            printing.a4_by_default(wb)
        if outcome.should_commit:
            found = guard.new_unsafe(wb, before)
            if found:
                discard_deferred(outcome.deferred)
                return WriteReport(_unsafe_refusal(call, found), False, [])

        def save(fh) -> None:
            if not needs_package_pass(path):
                wb.save(fh)
                return
            buf = io.BytesIO()
            wb.save(buf)
            fh.write(finish_package(buf.getvalue(), path, macro_parts))

        counts = computed.formula_counts(wb)
        if any(counts.values()):
            # Excel computes on open the formulas the splice leaves empty.
            wb.calculation.fullCalcOnLoad = True
        if not outcome.should_save_main or not any(counts.values()):
            return call.commit(outcome, kind=KIND, fmt=FMT, save=save, readback=lambda: _readback(job),
                               baseline=baseline)
        marks: list = []
        text = _readback(job, marks)
        outside = computed.outside_reads(wb, computed.outside_parts(src) if call.edit_existing else [])
        if cells_before is not None:
            computed.save_carry(call.work_dir, computed.carry_facts(wb, cells_before, names_before))
        return call.stage(outcome, save=save, readback=lambda: text, baseline=baseline,
                          facts={"formulas": counts, "outside": outside, "marks": marks})
    finally:
        if wb.vba_archive is not None:
            wb.vba_archive.close()


def _finish_xlsx(staged: Staged, call: WriteCall, rendered: Rendered) -> WriteReport:
    """Worker B: the values written beside the formulas (recalculated, or
    kept from the file when they still hold), the readback with them, the
    commit."""
    facts = staged.facts
    outside = facts.get("outside") or []
    warnings = [computed.outside_note(outside)] if outside else []
    why_not = "" if outside else rendered.note
    done: list[recalc.Filled] = []

    def splice(path: str) -> None:
        carry = computed.load_carry(call.work_dir)
        filled = recalc.fill(path, expected=facts["formulas"], computed=rendered.payload,
                             original=call.path if carry is not None else None, carry=carry)
        done.append(filled)
        warnings.extend(computed.notes(filled))

    return call.commit_staged(
        staged, kind=KIND, fmt=FMT, transform=splice, warnings=warnings,
        readback=lambda _path: computed.readback(staged.readback, facts["marks"], done[0] if done else None,
                                                 why_not))


# ---------------------------------------------------------------------------
# Write — the catalogue
# ---------------------------------------------------------------------------


def _friendly(spec: OpSpec) -> OpSpec:
    """The operation with its on/off words read as booleans first, and an
    unexpected failure in plain words: openpyxl's class reprs and Python's
    keyword-argument phrasing mean nothing to a caller."""
    handler = spec.handler

    @functools.wraps(handler)
    def run(job, ctx, op):
        values.loosen(spec.keys, op)
        try:
            handler(job, ctx, op)
        except (OpError, NoOp):
            raise
        except ValueError as exc:
            raise OpError(Code.BAD_VALUE, _friendly_error(exc)) from exc
        except (KeyError, TypeError, AttributeError) as exc:
            logger.warning(f"write_xlsx op #{ctx.index} '{ctx.op}' failed: {exc}")
            raise OpError(Code.ERROR, _friendly_error(exc),
                          hint=f'{{"op": "help", "name": "{ctx.op}"}} shows the full shape.') from exc
    return replace(spec, handler=run)


_SHEET = KeySpec("sheet", ("str",))
_RANGE = KeySpec("range", ("str",), required=True, help="A1 range, e.g. 'B2:D10'")
_COUNT = KeySpec("count", ("int",), default=1)
_LINE = ("str", "int")
_COLOR = ("color",)

_DATES_NOTE = (
    "ADDRESSING: A1 notation, columns are letters and rows 1-based numbers; ranges 'B2:D10' or "
    "sheet-qualified 'Data!A1:C7'; sheet defaults to the first sheet. Colours: hex (#1F4E79; 8 digits are ARGB), CSS names, rgb(), "
    "theme slots (accent1). DATES: strict ISO strings ('2026-03-27', '2026-03-27T14:30', '14:30') "
    "become real dates displayed dd/mm/yyyy; '27/03/2026'-style text lands as TEXT with a warning."
)

_OP_SPECS = [
    # --- sheets ---
    OpSpec("create_sheet", _op_create_sheet, (
        KeySpec("name", ("str",), required=True),
        KeySpec("position", ("int",), help="0-based index; default last"),
    ), "SHEETS", aliases=("add_sheet", "new_sheet"),
        examples=({"op": "create_sheet", "name": "Data", "position": 0},)),
    OpSpec("delete_sheet", _op_delete_sheet, (KeySpec("name", ("str",), required=True),), "SHEETS",
           aliases=("remove_sheet",),
           note="refuses to delete the last sheet; formulas and names that read it become #REF!, "
                "charts that read it are named in a warning",
           setup=({"op": "create_sheet", "name": "Old"},),
           examples=({"op": "delete_sheet", "name": "Old"},)),
    OpSpec("rename_sheet", _op_rename_sheet, (
        KeySpec("old_name", ("str",), required=True, aliases=("name",)),
        KeySpec("new_name", ("str",), required=True),
    ), "SHEETS",
        note="formulas, names, validations, conditional formats and charts that name the sheet follow "
             "the new name",
        examples=({"op": "rename_sheet", "old_name": "Sheet", "new_name": "Summary"},)),
    OpSpec("copy_sheet", _op_copy_sheet, (
        KeySpec("source", ("str",), required=True, aliases=("name",)),
        KeySpec("new_name", ("str",), required=True),
    ), "SHEETS", aliases=("duplicate_sheet",),
        note="copies cells and styles; charts and images are not copied",
        examples=({"op": "copy_sheet", "source": "Sheet", "new_name": "Copy"},)),
    OpSpec("protect_sheet", _op_protect_sheet, (
        _SHEET, KeySpec("password", ("str",)),
        *(flag_key(k, default=False) for k in (
            "allow_formatting_cells", "allow_formatting_columns", "allow_formatting_rows",
            "allow_insert_columns", "allow_insert_rows", "allow_sort", "allow_filter")),
    ), "SHEETS", aliases=("protect",),
        examples=({"op": "protect_sheet", "password": "pw", "allow_sort": True, "allow_filter": True,
                   "allow_formatting_cells": True, "allow_formatting_columns": True,
                   "allow_formatting_rows": True, "allow_insert_columns": True,
                   "allow_insert_rows": True},)),
    # --- cells ---
    OpSpec("write_cells", _op_write_cells, (
        _SHEET,
        KeySpec("cells", ("list",), item=(
            KeySpec("cell", ("str",), required=True, help="A1 address"),
            KeySpec("value", ("any",), default=""),
            KeySpec("type", ("str",), help="date | datetime | time | text"),
            KeySpec("format", ("str",), aliases=("number_format",)),
        )),
        KeySpec("data", ("list",), aliases=("rows", "values"), help="2-D row-major array"),
        KeySpec("start_cell", ("str",), default="A1"),
    ), "CELLS", one_of=(("cells", "data"),),
        aliases=("write_cell", "set_cell", "set_cells", "write", "set_value", "update_cells"),
        note="cells: [{cell, value, type?, format?}] OR data: 2D row-major array + start_cell",
        detail=(
            "data[0][0] lands AT start_cell (default A1), data[0][1] one column to its right. "
            "Formulas inline as '=SUM(B2:B9)'. Strict ISO strings ('2026-03-27', "
            "'2026-03-27T14:30', '14:30') become real dates displayed dd/mm/yyyy; "
            "'27/03/2026'-style text is never guessed and lands as TEXT with a warning. Per-cell "
            "type: date | datetime | time (same strict ISO, warns on non-ISO) | text (opt out); "
            f"{_NUMBER_FORMAT_HELP} — wins over the automatic date display."
        ),
        examples=(
            {"op": "write_cells", "cells": [{"cell": "A1", "value": "Total"},
                                            {"cell": "B1", "value": "2026-03-27", "type": "date",
                                             "format": "date"}]},
            {"op": "write_cells", "sheet": "Sheet", "start_cell": "A2", "data": [[1, 2], [3, "=A3+B3"]]},
        )),
    OpSpec("set_formula", _op_set_formula, (
        _SHEET, KeySpec("cell", ("str",), required=True), KeySpec("formula", ("str",), required=True),
    ), "CELLS", aliases=("add_formula", "write_formula"),
        note="'=' is auto-prepended; functions that reach the network or run a program (WEBSERVICE, "
             "IMAGE, RTD, CALL, DDE links...) are refused here and wherever a formula is stored",
        examples=({"op": "set_formula", "cell": "C1", "formula": "SUM(A1:B1)"},)),
    OpSpec("merge_cells", _op_merge_cells, (_SHEET, _RANGE), "CELLS", aliases=("merge",),
           examples=({"op": "merge_cells", "range": "A1:B1"},)),
    OpSpec("unmerge_cells", _op_unmerge_cells, (_SHEET, _RANGE), "CELLS", aliases=("unmerge",),
           setup=({"op": "merge_cells", "range": "A1:B1"},),
           examples=({"op": "unmerge_cells", "range": "A1:B1"},)),
    OpSpec("clear_range", _op_clear_range, (
        _SHEET, _RANGE, flag_key("clear_styles", default=False),
    ), "CELLS", aliases=("clear", "clear_cells"),
        note="clear_styles: true also resets fonts, fills, borders and formats",
        examples=({"op": "clear_range", "range": "A1:B2", "clear_styles": True},)),
    OpSpec("copy_range", _op_copy_range, (
        _SHEET, KeySpec("source_range", ("str",), required=True),
        KeySpec("target_start", ("str",), required=True), KeySpec("target_sheet", ("str",)),
        KeySpec("formulas", ("str",), default=_FORMULAS_ADJUST,
                help="adjust (relative references move, as in Excel) | verbatim"),
    ), "CELLS", aliases=("copy", "copy_cells"), note="copies values AND styles",
        setup=({"op": "write_cells", "cells": [{"cell": "A1", "value": 1}, {"cell": "B1", "value": "=A1*2"}]},),
        examples=({"op": "copy_range", "source_range": "A1:B1", "target_start": "A3", "target_sheet": "Sheet",
                   "formulas": "adjust"},)),
    # --- rows / columns ---
    OpSpec("insert_rows", _op_insert_rows, (
        _SHEET, KeySpec("row", ("int",), required=True), _COUNT,
    ), "ROWS / COLUMNS",
        note="inserts before row; references everywhere follow their cells (formulas, names, merges, "
             "validations, conditional formats, tables, filters, charts, pictures, row heights, "
             "freeze panes)",
        examples=({"op": "insert_rows", "row": 2, "count": 2},)),
    OpSpec("delete_rows", _op_delete_rows, (
        _SHEET, KeySpec("row", ("int",), required=True), _COUNT,
    ), "ROWS / COLUMNS", note="references to deleted cells become #REF!; ranges shrink",
        examples=({"op": "delete_rows", "row": 2, "count": 1},)),
    OpSpec("insert_columns", _op_insert_columns, (
        _SHEET, KeySpec("column", _LINE, required=True, help="letter or 1-based index"), _COUNT,
    ), "ROWS / COLUMNS", note="column: letter or 1-based index; references follow their cells",
        examples=({"op": "insert_columns", "column": "B", "count": 1},)),
    OpSpec("delete_columns", _op_delete_columns, (
        _SHEET, KeySpec("column", _LINE, required=True, help="letter or 1-based index"), _COUNT,
    ), "ROWS / COLUMNS",
        note="column: letter or 1-based index; references to deleted cells become #REF!",
        examples=({"op": "delete_columns", "column": 2},)),
    OpSpec("move_rows", _op_move_rows, (
        _SHEET, KeySpec("row", ("int",), required=True), _COUNT, KeySpec("to", ("int",), required=True),
    ), "ROWS / COLUMNS", aliases=("move_row",),
        note="cuts rows row..row+count-1 and inserts them before row `to` (numbered as before the "
             "move); references follow the moved cells",
        setup=({"op": "write_cells", "start_cell": "A1", "data": [["a"], ["b"], ["c"]]},),
        examples=({"op": "move_rows", "row": 1, "count": 1, "to": 4},)),
    OpSpec("move_columns", _op_move_columns, (
        _SHEET, KeySpec("column", _LINE, required=True), _COUNT, KeySpec("to", _LINE, required=True),
    ), "ROWS / COLUMNS", aliases=("move_column", "move_cols"),
        note="column and to: letters or 1-based indexes; cuts the columns and inserts them before "
             "column `to`",
        setup=({"op": "write_cells", "start_cell": "A1", "data": [["a", "b", "c"]]},),
        examples=({"op": "move_columns", "column": "C", "count": 1, "to": "A"},)),
    OpSpec("set_column_width", _op_set_column_width, (
        _SHEET, KeySpec("column", _LINE, required=True), KeySpec("width", ("float",), required=True,
                                                                  help="in characters"),
    ), "ROWS / COLUMNS", examples=({"op": "set_column_width", "column": "A", "width": 18},)),
    OpSpec("set_row_height", _op_set_row_height, (
        _SHEET, KeySpec("row", ("int",), required=True),
        KeySpec("height", ("length",), required=True, unit="pt"),
    ), "ROWS / COLUMNS", examples=({"op": "set_row_height", "row": 1, "height": 28},)),
    OpSpec("auto_column_width", _op_auto_column_width, (
        _SHEET, KeySpec("columns", ("list", "str"), of=("str",),
                        help="column letters, a list or 'A, C' or 'A:D'; omit for every column"),
    ), "ROWS / COLUMNS", aliases=("autofit", "auto_fit", "auto_fit_columns", "autofit_columns"),
        setup=({"op": "write_cells", "cells": [{"cell": "A1", "value": "a longer heading"}]},),
        examples=({"op": "auto_column_width", "columns": ["A"]},)),
    OpSpec("freeze_panes", _op_freeze_panes, (
        _SHEET, KeySpec("cell", ("str",), required=True),
    ), "ROWS / COLUMNS", aliases=("freeze", "freeze_pane"), note="'B2' freezes row 1 and column A",
        examples=({"op": "freeze_panes", "cell": "B2"},)),
    # --- formatting ---
    OpSpec("set_style", _op_set_style, (
        _SHEET, _RANGE,
        flag_key("bold"), flag_key("italic"),
        KeySpec("underline", ("bool", "str"), help="true, false or single | double"),
        flag_key("strikethrough"), KeySpec("font_size", ("float",)),
        KeySpec("font_color", _COLOR, aliases=("color",)), KeySpec("font_name", ("str",)),
        KeySpec("fill_color", _COLOR, aliases=("fill", "background")),
        KeySpec("border", ("bool", "str", "dict"), help="true, false, a style name, or an object", fields=(
            KeySpec("style", ("str",), default="thin"), KeySpec("color", _COLOR, default="000000"),
            *(flag_key(side) for side in _BORDER_SIDES),
        )),
        KeySpec("number_format", ("str",), aliases=("format",)),
        KeySpec("alignment", ("str", "dict"), fields=(
            KeySpec("horizontal", ("str",)), KeySpec("vertical", ("str",)),
            flag_key("wrap_text"), KeySpec("text_rotation", ("float",)),
            KeySpec("indent", ("float",)),
        )),
        flag_key("wrap_text"), KeySpec("text_rotation", ("float",)),
        KeySpec("protection", ("bool", "str", "dict"), help="true, false, locked | unlocked, or an object",
                fields=(
            flag_key("locked"), flag_key("hidden"),
        )),
    ), "FORMATTING", aliases=("format", "format_cells", "format_range", "style", "style_range", "apply_style"),
        note="only the given properties change, the rest of each cell's style is kept",
        detail=(
            "border: true (a thin box), false (no border) or {style: thin|medium|thick|dashed|double, "
            "color, left, right, top, bottom} — name sides true to draw only those (the others keep "
            "what they have), false to clear them; with no side named true every side not named "
            "false is drawn. alignment: 'center' or {horizontal, vertical, wrap_text, text_rotation, "
            "indent}; bold, italic, underline and strikethrough accept false to turn the style off; "
            f"protection: true/false or {{locked, hidden}}; {_NUMBER_FORMAT_HELP}."
        ),
        examples=({"op": "set_style", "range": "A1:B2", "bold": True, "italic": False, "underline": True,
                   "strikethrough": False, "font_size": 12, "font_color": "#1F4E79", "font_name": "Arial",
                   "fill_color": "DDEBF7", "border": {"style": "thin", "color": "999999", "bottom": True,
                                                      "top": False, "left": False, "right": False},
                   "number_format": "number",
                   "alignment": {"horizontal": "center", "vertical": "top", "wrap_text": True,
                                 "text_rotation": 0, "indent": 0},
                   "wrap_text": True, "text_rotation": 0, "protection": {"locked": False, "hidden": False}},)),
    # --- features ---
    OpSpec("create_table", _op_create_table, (
        _SHEET, KeySpec("range", ("str",), required=True, help="the header row included"),
        KeySpec("name", ("str",)), KeySpec("style", ("str",), default="TableStyleMedium9"),
        flag_key("show_first_column", default=False),
        flag_key("show_last_column", default=False),
        flag_key("show_row_stripes", default=True),
        flag_key("show_column_stripes", default=False),
    ), "FEATURES", aliases=("add_table", "table"),
        note="range includes the header row; style e.g. TableStyleMedium9",
        setup=({"op": "write_cells", "start_cell": "A1", "data": [["Item", "Qty"], ["a", 1]]},),
        examples=({"op": "create_table", "range": "A1:B2", "name": "Items", "style": "TableStyleLight9",
                   "show_first_column": False, "show_last_column": False, "show_row_stripes": True,
                   "show_column_stripes": False},)),
    OpSpec("add_data_validation", _op_add_data_validation, (
        _SHEET, _RANGE,
        KeySpec("validation_type", ("str",), aliases=("type", "kind"),
                help="list | whole | decimal | date | time | textLength | custom"),
        KeySpec("values", ("list", "str"), aliases=("options", "items", "list")),
        KeySpec("operator", ("str",)), KeySpec("value", ("any",)), KeySpec("min", ("any",)),
        KeySpec("max", ("any",)), KeySpec("formula", ("str",)),
        flag_key("allow_blank"), flag_key("show_error"),
        KeySpec("error_title", ("str",), default="Invalid input"), KeySpec("error_message", ("str",)),
        KeySpec("error_style", ("str",), default="stop"), flag_key("show_prompt"),
        KeySpec("prompt_title", ("str",)), KeySpec("prompt_message", ("str",)),
    ), "FEATURES", aliases=("add_validation", "add_dropdown", "data_validation"),
        note="validation_type: list | whole | decimal | date | time | textLength | custom",
        detail=(
            "list: values = array of literal items, or a reference string ('=SupplierList', "
            "\"'Data'!$B$2:$B$50\"). whole/decimal/date/time: operator (between | notBetween need "
            "min + max; greaterThan, lessThan, equal, notEqual, greaterThanOrEqual, lessThanOrEqual "
            "need value) — date/time bounds as ISO '2026-01-31' / '14:30'. textLength: max (or "
            "operator + value). custom: formula. show_error + error_title/error_message/error_style "
            "(stop|warning|information), show_prompt + prompt_title/prompt_message, allow_blank. "
            "Re-adding a rule on the same range replaces it; Excel allows one rule per cell."
        ),
        examples=(
            {"op": "add_data_validation", "range": "B2:B9", "validation_type": "list",
             "values": ["Yes", "No"], "allow_blank": True, "show_error": True, "error_title": "Pick one",
             "error_message": "Choose Yes or No", "error_style": "stop", "show_prompt": True,
             "prompt_title": "Answer", "prompt_message": "Yes or No"},
            {"op": "add_data_validation", "range": "C2:C9", "validation_type": "whole",
             "operator": "between", "min": 1, "max": 10},
            {"op": "add_data_validation", "range": "D2:D9", "validation_type": "decimal",
             "operator": "greaterThan", "value": 0},
            {"op": "add_data_validation", "range": "E2:E9", "validation_type": "custom",
             "formula": "LEN(E2)<10"},
        )),
    OpSpec("remove_data_validation", _op_remove_data_validation, (
        _SHEET, KeySpec("range", ("str",)), flag_key("all"),
    ), "FEATURES", one_of=(("range", "all"),),
        aliases=("remove_validation", "clear_validation", "clear_data_validation"),
        note="range removes every rule whose cells intersect it ('B2:B50 D2:D50' allowed); all: true "
             "clears the sheet",
        setup=({"op": "add_data_validation", "range": "B2:B9", "values": ["a", "b"]},),
        examples=({"op": "remove_data_validation", "range": "B2"},
                  {"op": "remove_data_validation", "all": True})),
    OpSpec("conditional_format", _op_conditional_format, (
        _SHEET, _RANGE,
        KeySpec("rule_type", ("str",), required=True, aliases=("type", "rule"),
                help="cell_is | formula | color_scale | data_bar | icon_set"),
        KeySpec("operator", ("str",)), KeySpec("formula", ("any",), aliases=("value",)),
        KeySpec("fill_color", _COLOR, aliases=("fill", "background")), KeySpec("font_color", _COLOR),
        flag_key("bold"), flag_key("italic"),
        flag_key("stop_if_true", aliases=("stopIfTrue",)),
        KeySpec("colors", ("list",), of=_COLOR),
        KeySpec("start_type", ("str",)), KeySpec("start_value", ("any",)), KeySpec("start_color", _COLOR),
        KeySpec("mid_type", ("str",)), KeySpec("mid_value", ("any",)), KeySpec("mid_color", _COLOR),
        KeySpec("end_type", ("str",)), KeySpec("end_value", ("any",)), KeySpec("end_color", _COLOR),
        KeySpec("color", _COLOR), flag_key("show_value", aliases=("showValue",)),
        KeySpec("min_length", ("int",)), KeySpec("max_length", ("int",)),
        KeySpec("icon_style", ("str",), aliases=("icon_set", "iconSet")),
        KeySpec("threshold_type", ("str",)), KeySpec("values", ("list",)),
        flag_key("percent"), flag_key("reverse"),
        KeySpec("params", ("dict",), help="the older nested form, same keys"),
    ), "FEATURES", reads_whole_op=True,
        aliases=("add_conditional_format", "add_conditional_formatting", "conditional_formatting"),
        note="rule_type: cell_is | formula | color_scale | data_bar | icon_set",
        detail=(
            "cell_is: operator (greaterThan, lessThan, between, notBetween, equal, notEqual, "
            "greaterThanOrEqual, lessThanOrEqual — or > < >= <= = !=; containsText, notContains, "
            "beginsWith, endsWith) + formula (a number, a cell ref, or text — quoted automatically "
            "unless it looks like a cell ref; between takes [low, high]) + at least one style: "
            "fill_color, font_color, bold, italic. formula: formula written for the range's top-left "
            "cell ('$C2>100') + the same style keys. color_scale: colors [min_hex, max_hex] or [min, "
            "mid, max] (or start_/mid_/end_ type|value|color with types min|max|num|percent|"
            "percentile|formula). data_bar: color (default 638EC6), show_value. icon_set: icon_style "
            "(3TrafficLights1, 3Arrows, 3Symbols, 4Arrows, 4Rating, 5Rating, 5Arrows…), "
            "threshold_type (percent | num | percentile), values (one per icon), reverse, show_value. "
            "stop_if_true on any rule. params: {…} the older nested form, same keys."
        ),
        examples=(
            {"op": "conditional_format", "range": "B2:B9", "rule_type": "cell_is", "operator": ">",
             "formula": 100, "fill_color": "FFC7CE", "font_color": "9C0006", "bold": True,
             "italic": False, "stop_if_true": True},
            {"op": "conditional_format", "range": "C2:C9", "rule_type": "color_scale",
             "colors": ["F8696B", "FFEB84", "63BE7B"]},
            {"op": "conditional_format", "range": "D2:D9", "rule_type": "color_scale",
             "start_type": "num", "start_value": 0, "start_color": "FFFFFF", "mid_type": "percentile",
             "mid_value": 50, "mid_color": "FFEB84", "end_type": "num", "end_value": 10,
             "end_color": "63BE7B"},
            {"op": "conditional_format", "range": "E2:E9", "rule_type": "data_bar", "color": "638EC6",
             "show_value": True, "min_length": 0, "max_length": 100},
            {"op": "conditional_format", "range": "F2:F9", "rule_type": "icon_set",
             "icon_style": "3Arrows", "threshold_type": "percent", "values": [0, 33, 67],
             "percent": True, "reverse": False},
            {"op": "conditional_format", "range": "G2:G9", "rule_type": "formula",
             "params": {"formula": "$G2>5", "fill": "FFEB9C"}},
        )),
    OpSpec("remove_conditional_format", _op_remove_conditional_format, (
        _SHEET, KeySpec("range", ("str",)), flag_key("all"),
    ), "FEATURES", one_of=(("range", "all"),),
        aliases=("remove_conditional_formatting", "clear_conditional_formatting", "clear_conditional_format"),
        note="range removes every rule whose cells intersect it; all: true clears the sheet",
        setup=({"op": "conditional_format", "range": "B2:B9", "rule_type": "data_bar"},),
        examples=({"op": "remove_conditional_format", "range": "B2"},
                  {"op": "remove_conditional_format", "all": True})),
    OpSpec("auto_filter", _op_auto_filter, (_SHEET, _RANGE), "FEATURES",
           aliases=("add_filter", "set_filter", "autofilter", "add_auto_filter", "set_auto_filter"),
           examples=({"op": "auto_filter", "range": "A1:C9"},)),
    OpSpec("define_name", _op_define_name, (
        KeySpec("name", ("str",), required=True),
        KeySpec("range", ("str",), required=True, aliases=("value", "ref", "refers_to")),
        _SHEET,
    ), "FEATURES", aliases=("add_named_range", "create_named_range", "named_range"),
        note="a range containing '!' is used as-is; a bare range is qualified with sheet",
        examples=({"op": "define_name", "name": "Rate", "range": "$B$1", "sheet": "Sheet"},)),
    # --- charts ---
    OpSpec("add_chart", _op_add_chart, (
        _SHEET,
        KeySpec("chart_type", ("str",), default="column", aliases=("type", "kind")),
        KeySpec("anchor", ("str",), default="E1", aliases=("position", "cell", "at")),
        KeySpec("title", ("str",)),
        KeySpec("x_axis_title", ("str",), aliases=("x_axis", "x_label", "x_title")),
        KeySpec("y_axis_title", ("str",), aliases=("y_axis", "y_label", "y_title")),
        KeySpec("width", ("length",), default=15, unit="cm"),
        KeySpec("height", ("length",), default=7.5, unit="cm"),
        KeySpec("style", ("int",), aliases=("chart_style",), help="1-48"),
        flag_key("stacked", default=False),
        KeySpec("legend", ("bool", "str"), help="r | l | t | b | tr | false"),
        flag_key("show_percent", aliases=("show_percentage",)),
        flag_key("show_values", aliases=("show_value",)),
        flag_key("titles_from_data", default=True),
        KeySpec("data_range", ("str",), aliases=("range", "data")),
        KeySpec("categories", ("str", "list"), aliases=("categories_range", "labels")),
        KeySpec("series", ("list", "dict", "str")),
    ), "CHARTS", one_of=(("data_range", "series"),), aliases=("create_chart", "insert_chart", "chart"),
        note="chart_type: column (vertical) | bar (HORIZONTAL) | line | pie | doughnut | scatter | area; "
             "anchor: top-left cell (default E1)",
        detail=(
            "DATA, one of: data_range 'A1:C7' or 'Data!A1:C7' — column 1 = categories, row 1 = series "
            "names (titles_from_data: false ⇒ no header row), one series per further column. OR "
            "categories + series: categories = a range string ('A2:A7') or a list of labels; series = "
            "[{name?, values}] where values is a one-column/one-row range string ('B2:B7') or a list "
            "of numbers (a bare range string or a list of range strings also works). Ranges are "
            "referenced in place, never copied; literal lists are written to a data block below the "
            "sheet's used range. Sheet-qualified ranges may read any sheet. OPTIONS: title, "
            "x_axis_title, y_axis_title, width + height in cm (default 15 x 7.5), style 1-48, stacked "
            "(bar/column/line/area), legend (r | l | t | b | tr | false), show_percent and show_values "
            "(data labels). Renaming a sheet later updates the chart's references; deleting it is "
            "warned about."
        ),
        setup=({"op": "write_cells", "start_cell": "A1", "data": [["m", "v"], ["jan", 1], ["feb", 2]]},),
        examples=(
            {"op": "add_chart", "data_range": "A1:B3", "chart_type": "line", "anchor": "D2",
             "title": "Trend", "x_axis_title": "Month", "y_axis_title": "Value", "width": 12,
             "height": "6cm", "style": 10, "stacked": False, "legend": "b", "show_values": True,
             "titles_from_data": True},
            {"op": "add_chart", "chart_type": "pie", "categories": ["a", "b"],
             "series": [{"name": "Share", "values": [3, 4]}], "show_percent": True, "legend": False},
        )),
    # --- images ---
    OpSpec("add_image", _op_add_image, (
        _SHEET, KeySpec("image_path", ("path",), required=True, aliases=("path", "image")),
        KeySpec("cell", ("str",), default="A1", aliases=("anchor",)),
        KeySpec("width", ("length",), unit="px"), KeySpec("height", ("length",), unit="px"),
    ), "IMAGES", aliases=("insert_image", "add_picture"),
        note="cell: top-left anchor (default A1); width/height in pixels",
        examples=({"op": "add_image", "image_path": "logo.png", "cell": "B2", "width": 40, "height": 20},)),
    OpSpec("add_equation", _op_add_equation, (
        _SHEET, KeySpec("latex", ("str",), required=True, aliases=("equation", "formula")),
        KeySpec("cell", ("str",), default="A1", aliases=("anchor",)),
        KeySpec("height", ("length",), default=40, unit="px"),
    ), "IMAGES", aliases=("equation", "add_latex"),
        note="LaTeX rendered as a picture at cell (default A1), height in px (default 40); the source "
             "is kept in a cell comment and re-running at the same cell replaces it",
        examples=({"op": "add_equation", "latex": "x^2", "cell": "B2", "height": 30},)),
    *annotations.OPS, *csv_import.OPS, *inventory.OPS, *printing.OPS,
]

CATALOG = Catalog(
    "write_xlsx", [_friendly(spec) for spec in _OP_SPECS],
    key_aliases={"sheet_name": "sheet", "worksheet": "sheet"}, notes=_DATES_NOTE, color_argb=True,
)


def contract_job(tmp_dir: str) -> _XlsxJob:
    """A fresh job for the key-coverage contract."""
    from openpyxl import Workbook

    return _XlsxJob(Workbook(), work_dir=tmp_dir)


def contract_fixtures(tmp_dir: str) -> dict[str, str]:
    """The files the contract's examples read."""
    from PIL import Image

    logo = os.path.join(tmp_dir, "logo.png")
    Image.new("RGB", (8, 4), (31, 78, 121)).save(logo)
    data = os.path.join(tmp_dir, "data.csv")
    with open(data, "w", encoding="utf-8") as fh:
        fh.write("id;amount;day\n007;1.234,5;2026-03-27\n")
    return {"logo.png": logo, "data.csv": data}
