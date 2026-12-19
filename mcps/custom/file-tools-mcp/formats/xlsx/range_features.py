"""write_xlsx's range features: data validation, tables, filters, names and the
conditional-format operations."""

import datetime
import uuid

from formats.xlsx.cell_coercion import _ISO_DATE_RE, _ISO_DATETIME_RE, _ISO_TIME_RE
from formats.xlsx.conditional_formats import (
    _CF_COMPARISONS,
    _conditional_format,
    _remove_conditional_format,
)
from formats.xlsx.opkit import (
    _SHEET_RANGE_RE,
    _get_sheet,
    _refuse_unsafe,
    _sqref_intersects,
    _stored_bare,
    _strip_leading_eq,
    _XlsxJob,
)
from results import NoOp, OpCtx

_DV_TYPES = ("list", "whole", "decimal", "date", "time", "textLength", "custom")


_DV_TYPE_ALIASES = {
    "dropdown": "list", "integer": "whole", "int": "whole", "number": "decimal",
    "float": "decimal", "text_length": "textLength", "textlength": "textLength",
    "length": "textLength", "formula": "custom", "expression": "custom",
}


def _dv_type(text) -> str:
    raw = str(text).strip()
    kind = _DV_TYPE_ALIASES.get(raw.lower(), raw)
    if kind not in _DV_TYPES:
        raise ValueError(
            f"validation_type '{text}' is not one of: {', '.join(_DV_TYPES)}"
        )
    return kind


def _dv_operator(text) -> str:
    key = str(text).strip().replace("_", "").replace(" ", "").lower()
    op = _CF_COMPARISONS.get(key)
    if not op:
        raise ValueError(
            f"operator '{text}' is not one of: between, notBetween, equal, "
            f"notEqual, greaterThan, greaterThanOrEqual, lessThan, "
            f"lessThanOrEqual (or > < >= <= = !=)"
        )
    return op


def _dv_bound(v, dv_type: str) -> str:
    """A validation bound as formula text. ISO dates/times become DATE()/
    TIME() — a bare '2026-01-31' inside the rule is text to Excel and the
    rule silently rejects everything."""
    s = _strip_leading_eq(str(v).strip())
    _refuse_unsafe(s, "a validation bound")
    if dv_type == "date":
        if _ISO_DATETIME_RE.fullmatch(s):
            raise ValueError(f"date bound '{v}' includes a time — use a date (YYYY-MM-DD)")
        if _ISO_DATE_RE.fullmatch(s):
            d = datetime.date.fromisoformat(s)
            return f"DATE({d.year},{d.month},{d.day})"
    if dv_type == "time" and _ISO_TIME_RE.fullmatch(s):
        t = datetime.time.fromisoformat(s)
        return f"TIME({t.hour},{t.minute},{t.second})"
    return s


def _op_create_table(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.worksheet.table import Table, TableStyleInfo

    ws = _get_sheet(job.wb, op)
    table_range = op["range"]
    table_name = op.get("name") or f"Table_{uuid.uuid4().hex[:8]}"
    style = op.get("style", "TableStyleMedium9")
    tab = Table(displayName=table_name, ref=table_range)
    tab.tableStyleInfo = TableStyleInfo(
        name=style,
        showFirstColumn=op.get("show_first_column", False),
        showLastColumn=op.get("show_last_column", False),
        showRowStripes=op.get("show_row_stripes", True),
        showColumnStripes=op.get("show_column_stripes", False),
    )
    ws.add_table(tab)


def _table_headers(wb) -> list[str]:
    """Each new table's header row made what Excel requires (text, filled,
    unique), with a line for each table changed: Excel repairs a table whose
    headers are numbers, blanks or repeats when it opens the file."""
    from openpyxl.utils import range_boundaries

    warnings: list[str] = []
    for ws in wb.worksheets:
        for table in ws.tables.values():
            if table.tableColumns:
                continue
            c1, r1, c2, _r2 = range_boundaries(table.ref)
            seen: set[str] = set()
            changed: list[str] = []
            for n, col in enumerate(range(c1, c2 + 1), start=1):
                cell = ws.cell(row=r1, column=col)
                value = cell.value
                text = (f"Column{n}" if value is None or str(value).strip() == ""
                        else str(int(value)) if isinstance(value, float) and value.is_integer() else str(value))
                base, k = text, 2
                while text.casefold() in seen:
                    text, k = f"{base}{k}", k + 1
                seen.add(text.casefold())
                if text != value:
                    cell.value = text
                    changed.append(f"{cell.coordinate} '{text}'")
            if changed:
                warnings.append(f"table {table.displayName}: a table needs a different text header in every column, "
                                f"so these headers were set: {', '.join(changed[:6])}"
                                + (f" and {len(changed) - 6} more" if len(changed) > 6 else ""))
    return warnings


_LIST_VALIDATION = "list"


def _op_add_data_validation(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.worksheet.datavalidation import DataValidation

    ws = _get_sheet(job.wb, op)
    dv_range = op["range"]
    if op.get("validation_type") is None:
        if op.get("values") is None:
            raise ValueError(
                "validation_type is required (list | whole | decimal | "
                "date | time | textLength | custom); values alone "
                "implies list"
            )
        dv_type = "list"
    else:
        dv_type = _dv_type(op["validation_type"])
    dv = DataValidation(type=dv_type)

    if dv_type == _LIST_VALIDATION:
        values = op.get("values")
        if values is None or values == [] or values == "":
            raise ValueError(
                "list validation needs values: an array of items or "
                "a reference string ('=Names', \"'Data'!$B$2:$B$50\")"
            )
        if (
            isinstance(values, list)
            and len(values) == 1
            and (
                str(values[0]).startswith("=")
                or _SHEET_RANGE_RE.fullmatch(str(values[0]))
            )
        ):
            # A single formula or range names the list's source: it is
            # written as that source, never quoted into a one-item text list.
            values = str(values[0])
        if isinstance(values, list):
            items = [str(v).replace('"', '""') for v in values]
            joined = ",".join(items)
            dv.formula1 = '"' + joined + '"'
            if len(joined) > 255:
                ctx.warn(
                    f"literal list is {len(joined)} chars — Excel "
                    f"caps in-formula lists at 255; put the items "
                    f"in cells and reference the range instead"
                )
            if any("," in str(v) for v in values):
                ctx.warn(
                    "literal items containing commas are split "
                    "into separate entries by Excel; put the "
                    "items in cells and reference the range "
                    "instead"
                )
        else:
            # Named range or sheet-qualified range reference
            ref = _stored_bare(job, ctx, _strip_leading_eq(str(values)), f"validation on {dv_range}")
            dv.formula1 = ref
            job.dv_name_refs.append((ctx.index, ref))
    elif dv_type == "custom":
        if not op.get("formula"):
            raise ValueError("custom validation needs formula")
        dv.formula1 = _stored_bare(job, ctx, _strip_leading_eq(str(op["formula"])),
                                   f"validation on {dv_range}")
    else:
        # whole / decimal / date / time / textLength: a rule with
        # no bound accepts nothing and says nothing — refuse it.
        default_op = "lessThanOrEqual" if dv_type == "textLength" else "between"
        operator = _dv_operator(op.get("operator") or default_op)
        dv.operator = operator
        if operator in ("between", "notBetween"):
            if op.get("min") is None or op.get("max") is None:
                raise ValueError(
                    f"{dv_type} validation with {operator} needs min and max"
                )
            dv.formula1 = _dv_bound(op["min"], dv_type)
            dv.formula2 = _dv_bound(op["max"], dv_type)
        else:
            bound = next(
                (op[k] for k in ("value", "formula", "max", "min")
                 if op.get(k) is not None),
                None,
            )
            if bound is None:
                raise ValueError(
                    f"{dv_type} validation with {operator} needs value"
                )
            dv.formula1 = _dv_bound(bound, dv_type)

    if op.get("allow_blank") is not None:
        dv.allow_blank = op["allow_blank"]
    if op.get("show_error"):
        dv.showErrorMessage = True
        dv.error = op.get("error_message", "")
        dv.errorTitle = op.get("error_title", "Invalid input")
        dv.errorStyle = op.get("error_style", "stop")
    if op.get("show_prompt"):
        dv.showInputMessage = True
        dv.prompt = op.get("prompt_message", "")
        dv.promptTitle = op.get("prompt_title", "")

    dv.add(dv_range)
    # Re-running a corrected op must replace the rule on the same
    # cells, not stack a second one — stacked same-sqref rules of
    # any type put Excel into repair.
    sq = str(dv.sqref)
    ws.data_validations.dataValidation = [
        r for r in ws.data_validations.dataValidation
        if str(r.sqref) != sq
    ]
    for existing in ws.data_validations.dataValidation:
        if _sqref_intersects(dv.sqref, existing.sqref):
            ctx.warn(
                f"the new rule overlaps the validation at "
                f"{existing.sqref} — Excel allows one rule per "
                f"cell; use remove_data_validation first"
            )
    ws.add_data_validation(dv)


def _op_remove_data_validation(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.worksheet.cell_range import MultiCellRange

    ws = _get_sheet(job.wb, op)
    rules = ws.data_validations.dataValidation
    if op.get("range"):
        target = MultiCellRange(op["range"])
        keep = [
            r for r in rules
            if not _sqref_intersects(r.sqref, target)
        ]
        removed = len(rules) - len(keep)
        if removed == 0:
            raise NoOp(f"no validation rules intersect {op['range']}")
        ws.data_validations.dataValidation = keep
    elif op.get("all"):
        removed = len(rules)
        if removed == 0:
            raise NoOp(f"'{ws.title}' has no validation rules")
        ws.data_validations.dataValidation = []
    else:
        raise NoOp("all: false removes nothing")
    ctx.note(f"{removed} rule(s) removed from '{ws.title}'")


def _op_conditional_format(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    _conditional_format(ws, op, ctx)


def _op_remove_conditional_format(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    _remove_conditional_format(ws, op, ctx)


def _op_auto_filter(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    ws.auto_filter.ref = op["range"]


def _op_define_name(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.workbook.defined_name import DefinedName

    name = op["name"]
    cell_range = _stored_bare(job, ctx, _strip_leading_eq(str(op["range"])), f"name {name}")
    if "!" in cell_range:
        # Already sheet-qualified — prefixing again produces an
        # invalid double-qualified reference.
        ref = cell_range
    else:
        sheet_name = op.get("sheet") or job.wb.sheetnames[0]
        ref = f"'{sheet_name}'!{cell_range}"
    defn = DefinedName(name, attr_text=ref)
    job.wb.defined_names.add(defn)
