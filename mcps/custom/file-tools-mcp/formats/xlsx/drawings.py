"""write_xlsx's drawings: charts, images and equations."""

import io
import os
import re

from equations import latex_to_png
from formats.xlsx.cell_coercion import (
    _coerce_cell_value,
    _flush_coercion,
    _set_coerced,
    _tally_coercion,
)
from formats.xlsx.opkit import _get_sheet, _store_formula, _XlsxJob
from formats.xlsx.read import (
    _anchor_cell,
    _equation_latex,
    _merged_anchor_map,
    _parse_cell_ref,
)
from results import Code, OpCtx, OpError
from units import to_cm, to_px

_SHEET_QUALIFIED_RE = re.compile(r"^(?:'((?:[^']|'')+)'|([^'!]+))!(.+)$", re.DOTALL)


_CHART_KINDS = ("column", "bar", "line", "pie", "doughnut", "scatter", "area")


_CHART_KIND_ALIASES = {
    "col": "column", "columns": "column", "vertical_bar": "column",
    "horizontal_bar": "bar", "bars": "bar", "lines": "line",
    "donut": "doughnut", "xy": "scatter",
}


_LEGEND_POSITIONS = {
    "r": "r", "l": "l", "t": "t", "b": "b", "tr": "tr",
    "right": "r", "left": "l", "top": "t", "bottom": "b", "top_right": "tr",
}


def _parse_ref_range(wb, ws, text, label: str):
    """(worksheet, (min_col, min_row, max_col, max_row)) for 'B2:D10',
    '$B$2:$D$10', 'Data!B2:D10' or "'My Sheet'!B2:D10". An unqualified
    range belongs to `ws`; a chart may read any sheet of the workbook."""
    from openpyxl.utils.cell import range_boundaries

    s = str(text).strip()
    m = _SHEET_QUALIFIED_RE.match(s)
    if m:
        title = (m.group(1) or m.group(2)).replace("''", "'")
        if title not in wb.sheetnames:
            raise ValueError(
                f"{label}: sheet '{title}' not found. Available: {wb.sheetnames}"
            )
        ws = wb[title]
        s = m.group(3)
    try:
        bounds = range_boundaries(s.replace("$", "").upper())
    except (ValueError, TypeError):
        raise ValueError(
            f"{label} '{text}' is not a valid A1 range (e.g. 'B2:D10' or 'Data!B2:D10')"
        ) from None
    return ws, bounds


def _parse_anchor(text) -> str:
    """A single cell for chart placement, normalised to 'K23'."""
    m = re.fullmatch(r"\$?([A-Za-z]{1,3})\$?(\d+)", str(text).strip())
    if not m:
        raise ValueError(f"anchor '{text}' is not a cell reference (e.g. 'K23')")
    return f"{m.group(1).upper()}{int(m.group(2))}"


def _chart_kind(text) -> tuple[str, bool]:
    """(kind, stacked) from a chart_type spelling; `column_stacked` and
    `stacked_bar` shapes fold into the stacked flag."""
    raw = str(text or "column").strip().lower().replace("-", "_").replace(" ", "_")
    stacked = raw.endswith("_stacked") or raw.startswith("stacked_")
    for suffix in ("_stacked", "_clustered", "_chart"):
        raw = raw.removesuffix(suffix)
    raw = raw.removeprefix("stacked_")
    kind = _CHART_KIND_ALIASES.get(raw, raw)
    if kind not in _CHART_KINDS:
        raise ValueError(
            f"chart_type '{text}' is not one of: {', '.join(_CHART_KINDS)} "
            "(bar = horizontal bars, column = vertical)"
        )
    return kind, stacked


def _series_length(bounds, label: str) -> int:
    """Point count of a one-column or one-row range; anything 2-D is an error
    (a block reads as one series per column only through data_range)."""
    c1, r1, c2, r2 = bounds
    if c1 != c2 and r1 != r2:
        raise ValueError(
            f"{label} must be a single column or a single row (e.g. 'B2:B7'), "
            f"not a block"
        )
    return (r2 - r1 + 1) if c1 == c2 else (c2 - c1 + 1)


def _free_row(ws) -> int:
    """First row of a literal chart-data block: below the used range with one
    blank row between; row 1 on an empty sheet (max_row reads 1 there)."""
    if not any(c.value is not None for c in ws._cells.values()):
        return 1
    return ws.max_row + 2


def _add_chart(job, ws, op: dict, ctx: OpCtx) -> None:
    """Build and place one chart. Data comes from `data_range` (first column =
    categories, header row = series names) or from `categories` + `series`,
    each a range string referenced in place or a literal list written to a
    data block. Every series is built through Series(): a one-row values
    range must stay ONE series (chart.add_data splits it per column)."""
    kind, stacked = _chart_kind(op.get("chart_type"))
    stacked = bool(op.get("stacked")) or stacked
    anchor = _parse_anchor(op.get("anchor") or "E1")
    warnings: list[str] = []

    # (values Reference, title text | None, title_from_data)
    if op.get("data_range") is not None:
        entries, cats = _entries_from_data_range(job.wb, ws, op)
    else:
        entries, cats = _entries_from_series(job, ws, op, ctx)

    if not entries:
        raise ValueError("no series — the chart would be empty")

    chart = _chart_with_series(kind, entries, cats)
    _style_chart(chart, op, kind, stacked, warnings)
    if kind in ("pie", "doughnut") and len(entries) > 1:
        warnings.append(f"{kind} charts show only the first series ({len(entries)} given)")

    ws.add_chart(chart, anchor)
    ctx.note(f"{kind} chart, {len(entries)} series, anchored at {anchor} on '{ws.title}'")
    for warning in warnings:
        ctx.warn(warning)


def _entries_from_data_range(wb, ws, op: dict) -> tuple[list[tuple], object]:
    """(series entries, categories) of a `data_range` block: categories in
    the first column, one series per further column."""
    from openpyxl.chart import Reference

    entries: list[tuple] = []
    ws_d, (c1, r1, c2, r2) = _parse_ref_range(wb, ws, op["data_range"], "data_range")
    tfd = bool(op.get("titles_from_data", True))
    if c2 - c1 + 1 < 2:
        raise ValueError(
            f"data_range '{op['data_range']}' has a single column — a chart "
            f"needs categories in the first column and at least one value "
            f"column (e.g. A1:B7), or pass categories + series"
        )
    if tfd and r2 - r1 + 1 < 2:
        raise ValueError(
            f"data_range '{op['data_range']}' is only a header row — add "
            f"data rows or pass titles_from_data: false"
        )
    first = r1 + 1 if tfd else r1
    cats = Reference(ws_d, min_col=c1, min_row=first, max_row=r2)
    for n, col in enumerate(range(c1 + 1, c2 + 1), start=1):
        ref = Reference(ws_d, min_col=col, min_row=r1 if tfd else first, max_row=r2)
        entries.append((ref, None if tfd else f"Series {n}", tfd))
    return entries, cats


def _series_specs(op: dict) -> list[dict]:
    """The `series` argument as checked `{name?, values}` objects."""
    series_in = op.get("series")
    if isinstance(series_in, (dict, str)):
        series_in = [series_in]
    if not isinstance(series_in, list) or not series_in:
        raise ValueError(
            "series must be a list of {name?, values} objects (or range strings)"
        )
    specs: list[dict] = []
    for i, item in enumerate(series_in):
        if isinstance(item, str):
            item = {"values": item}
        if not isinstance(item, dict):
            raise ValueError(
                f"series[{i}] must be an object {{name?, values}} or a range "
                f"string, got {type(item).__name__}"
            )
        item = {
            {"title": "name", "label": "name", "data": "values", "range": "values",
             "y": "values", "y_values": "values"}.get(k, k): v
            for k, v in item.items()
        }
        unknown = sorted(k for k in item if k not in ("name", "values"))
        if unknown:
            raise ValueError(
                f"series[{i}]: unknown key(s) {', '.join(repr(k) for k in unknown)}"
                f" — accepted: name, values"
            )
        if item.get("values") is None:
            raise ValueError(f"series[{i}] has no values")
        specs.append(item)
    return specs


def _entries_from_series(job, ws, op: dict, ctx: OpCtx) -> tuple[list[tuple], object]:
    """(series entries, categories) of `categories` + `series`: a range is
    referenced in place, a literal list written to a data block below the
    sheet's used range with write_cells' coercion."""
    from openpyxl.chart import Reference
    from openpyxl.utils import get_column_letter

    entries: list[tuple] = []
    cats = None
    n_points: int | None = None
    specs = _series_specs(op)

    categories = op.get("categories")
    cat_literal = isinstance(categories, list)
    literal_cols = [i for i, sp in enumerate(specs) if isinstance(sp["values"], list)]
    block_row = None
    block_col = 1
    tally = {"converted": 0, "warned": {}}

    wb = job.wb

    def _label(row: int, col: int, text) -> None:
        """A category or a series name: always text, never a formula."""
        cell = ws.cell(row=row, column=col, value=text)
        if isinstance(text, str):
            cell.data_type = "s"

    def _put(row: int, col: int, raw):
        """Literal data lands with the same coercion as write_cells; a
        formula among the values passes the same checks."""
        cell = ws.cell(row=row, column=col)
        if isinstance(raw, str) and raw.startswith("=") and len(raw) > 1:
            cell.value = _store_formula(job, ctx, ws, cell, raw)
            return
        val, kind_ = _coerce_cell_value(raw)
        kind_ = _set_coerced(cell, val, kind_, raw=raw)
        if kind_ is not None:
            _tally_coercion(tally, kind_, raw, f"{get_column_letter(col)}{row}")

    if cat_literal or literal_cols:
        block_row = _free_row(ws)

    if categories is None:
        pass
    elif cat_literal:
        n_points = len(categories)
        ws.cell(row=block_row, column=block_col, value="Category")
        for ri, cat in enumerate(categories):
            _label(block_row + 1 + ri, block_col, cat)
        cats = Reference(ws, min_col=block_col, min_row=block_row + 1,
                         max_row=block_row + n_points)
    else:
        ws_c, b = _parse_ref_range(wb, ws, categories, "categories")
        n_points = _series_length(b, "categories")
        cats = Reference(ws_c, min_col=b[0], min_row=b[1], max_col=b[2], max_row=b[3])

    for i, sp in enumerate(specs):
        name = sp.get("name")
        name = str(name) if name is not None else f"Series {i + 1}"
        vals = sp["values"]
        if isinstance(vals, list):
            if n_points is None:
                n_points = len(vals)
            if len(vals) != n_points:
                raise ValueError(
                    f"series '{name}' has {len(vals)} values but there are "
                    f"{n_points} categories"
                )
            col = block_col + (1 if cat_literal else 0) + literal_cols.index(i)
            _label(block_row, col, name)
            for ri, v in enumerate(vals):
                _put(block_row + 1 + ri, col, v)
            ref = Reference(ws, min_col=col, min_row=block_row + 1,
                            max_row=block_row + n_points)
        else:
            label = f"series '{name}' values"
            ws_v, b = _parse_ref_range(wb, ws, vals, label)
            length = _series_length(b, label)
            if n_points is None:
                n_points = length
            elif length != n_points:
                raise ValueError(
                    f"series '{name}' covers {length} cells but there are "
                    f"{n_points} categories"
                )
            ref = Reference(ws_v, min_col=b[0], min_row=b[1], max_col=b[2], max_row=b[3])
        entries.append((ref, name, False))

    if block_row is not None:
        n_block_cols = (1 if cat_literal else 0) + len(literal_cols)
        last_row = block_row + (n_points or 0)
        job.touch(ws, block_row, block_col, last_row, block_col + n_block_cols - 1)
        ctx.note(
            f"literal chart data written to "
            f"{get_column_letter(block_col)}{block_row}:"
            f"{get_column_letter(block_col + n_block_cols - 1)}{last_row} on '{ws.title}'"
        )
    _flush_coercion(tally, ctx, ws.title)
    return entries, cats


def _chart_with_series(kind: str, entries: list[tuple], cats):
    """The chart object of `kind` with its series and categories."""
    from openpyxl.chart import (
        AreaChart,
        BarChart,
        DoughnutChart,
        LineChart,
        PieChart,
        ScatterChart,
        Series,
    )

    chart = {
        "column": BarChart, "bar": BarChart, "line": LineChart, "pie": PieChart,
        "doughnut": DoughnutChart, "scatter": ScatterChart, "area": AreaChart,
    }[kind]()
    if kind in ("column", "bar"):
        chart.type = "col" if kind == "column" else "bar"
    if kind == "scatter":
        if cats is None:
            raise ValueError("scatter charts need categories (the X values)")
        for ref, title, tfd in entries:
            chart.series.append(Series(ref, xvalues=cats, title=title, title_from_data=tfd))
    else:
        for ref, title, tfd in entries:
            chart.series.append(Series(ref, title=title, title_from_data=tfd))
        if cats is not None:
            chart.set_categories(cats)
    return chart


_LEGEND_OFF = ("false", "none", "off", "hide")


def _style_chart(chart, op: dict, kind: str, stacked: bool, warnings: list[str]) -> None:
    """Title, axis titles, style, size, stacking, legend and data labels."""
    from openpyxl.chart.label import DataLabelList

    if op.get("title"):
        chart.title = str(op["title"])
    for key, axis, title in (("x_axis_title", "x_axis", op.get("x_axis_title")),
                             ("y_axis_title", "y_axis", op.get("y_axis_title"))):
        if title:
            if hasattr(chart, axis):
                getattr(chart, axis).title = str(title)
            else:
                warnings.append(f"{key} ignored — {kind} charts have no axes")
    if op.get("style") is not None:
        style = int(op["style"])
        if not 1 <= style <= 48:
            raise ValueError("style must be between 1 and 48")
        chart.style = style
    # A size of 0 means the default size, as it always did.
    width = to_cm(op.get("width") or 15, default="cm")
    height = to_cm(op.get("height") or 7.5, default="cm")
    if width <= 0 or height <= 0:
        raise ValueError("width and height are centimetres and must be positive")
    chart.width, chart.height = width, height
    if stacked:
        if kind in ("column", "bar"):
            chart.grouping = "stacked"
            chart.overlap = 100
        elif kind in ("line", "area"):
            chart.grouping = "stacked"
        else:
            warnings.append(f"stacked ignored — not meaningful for {kind} charts")
    legend = op.get("legend")
    if legend is False or (
        isinstance(legend, str) and legend.strip().lower() in _LEGEND_OFF
    ):
        chart.legend = None
    elif isinstance(legend, str):
        pos = _LEGEND_POSITIONS.get(legend.strip().lower())
        if pos is None:
            raise ValueError("legend must be r, l, t, b, tr or false")
        chart.legend.position = pos
    if op.get("show_percent") or op.get("show_values"):
        chart.dataLabels = DataLabelList()
        if op.get("show_percent"):
            chart.dataLabels.showPercent = True
        if op.get("show_values"):
            chart.dataLabels.showVal = True


def _op_add_chart(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    ws = _get_sheet(job.wb, op)
    _add_chart(job, ws, op, ctx)


# A picture is read whole (openpyxl opens it again at the save), under the cap
# the fetcher and the CSV import read one file with.
_IMAGE_MAX_BYTES = 64 * 1024 * 1024


def _op_add_image(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    from openpyxl.drawing.image import Image as XlImage

    import shared

    ws = _get_sheet(job.wb, op)
    with shared.safe_open_read(op["image_path"]) as fh:
        data = fh.read(_IMAGE_MAX_BYTES + 1)
    if len(data) > _IMAGE_MAX_BYTES:
        raise OpError(Code.BAD_VALUE, f"the picture is over the {_IMAGE_MAX_BYTES // (1024 * 1024)} MB one "
                      "picture takes", location="image_path", hint="Use a smaller picture.")
    img = XlImage(io.BytesIO(data))
    # A size of 0 means the picture's own size, as it always did.
    if op.get("width"):
        img.width = max(round(to_px(op["width"], default="px")), 1)
    if op.get("height"):
        img.height = max(round(to_px(op["height"], default="px")), 1)
    ws.add_image(img, op.get("cell", "A1"))


def _op_add_equation(job: _XlsxJob, ctx: OpCtx, op: dict) -> None:
    # LaTeX equation as a floating PNG anchored at a cell, plus
    # the source LaTeX in a cell comment (xlsx has no in-cell
    # math). The comment is the machine-readable source of truth;
    # picture and comment both survive later edits of the file.
    import tempfile

    from openpyxl.comments import Comment
    from openpyxl.drawing.image import Image as XlImage
    from openpyxl.utils import get_column_letter

    ws = _get_sheet(job.wb, op)
    latex = op.get("latex") or ""
    cell = op.get("cell", "A1")
    height_px = max(round(to_px(op.get("height", 40), default="px")), 1)
    col, row = _parse_cell_ref(cell)
    # A covered merged cell can't hold the marker comment and
    # would detach it from the picture — anchor both at the
    # merge anchor.
    row, col = _merged_anchor_map(ws).get((row, col), (row, col))
    cell = f"{get_column_letter(col)}{row}"
    # One equation per cell: an existing marked equation is
    # replaced. With several images at the anchor there is no
    # safe way to tell the equation from e.g. a logo — refuse.
    existing = [i for i in ws._images if _anchor_cell(i) == (col, row)]
    prior = ws[cell].comment
    if prior is not None and _equation_latex(prior.text or "") is not None and existing:
        if len(existing) > 1:
            raise ValueError(
                f"{len(existing)} images are anchored at {cell}; "
                "cannot replace the equation safely — move or "
                "remove the other image(s) first"
            )
        ws._images.remove(existing[0])
    # Rendered at 4x the display height; scale back for placement. The
    # file lives in the call's work folder: openpyxl reads it at save.
    fd, png = tempfile.mkstemp(suffix=".png", prefix="equation-", dir=job.work_dir or None)
    os.close(fd)
    w_px, h_px = latex_to_png(latex, png, display=True, height_px=height_px)
    # Comment before picture: if either step fails, nothing is
    # left half-placed (an unmarked picture could never be
    # replaced later).
    ws[cell].comment = Comment(f"LaTeX: {latex}", "file-tools")
    img = XlImage(png)
    img.width = max(w_px // 4, 1)
    img.height = max(h_px // 4, 1)
    ws.add_image(img, cell)
    job.touch(ws, row, col)
