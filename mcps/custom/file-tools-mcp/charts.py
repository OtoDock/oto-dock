"""Inline chart rendering for the file-tools MCP.

Creates charts as PNG images using matplotlib and pushes them inline
to the dashboard chat via _push_image_preview. Optionally saves to file.

matplotlib draws in a worker process (``isolation.run_parse``), never on
the server's event loop, with a ``Figure`` and the Agg canvas (no pyplot
state shared between charts); the parent validates, caps the size, saves
and pushes the PNG the worker returns.
"""

import functools
import io
import time

from shared import (
    _push_image_preview,
    _resolve_path,
    _to_agents_relative,
    safe_open_write,
)

# ---------------------------------------------------------------------------
# Default styling
# ---------------------------------------------------------------------------

DEFAULT_COLORS = [
    "#4F46E5", "#F59E0B", "#10B981", "#EF4444",
    "#8B5CF6", "#06B6D4", "#EC4899", "#84CC16",
    "#F97316", "#3B82F6", "#14B8A6", "#A855F7",
]
# A series under this contrast with the chart's background is hard to see.
MIN_CONTRAST = 1.5

# Comfortaa = the dashboard brand font (installed in the image via
# fonts-comfortaa); DejaVu fills glyphs Comfortaa lacks and is the full
# fallback wherever the font isn't installed (matplotlib warns, then falls
# back — output stays correct).
_FONTS = ["Comfortaa", "DejaVu Sans"]

# Shared geometry for the light styles: left-aligned bold title, no top/
# right/left spines, tick marks hidden, frameless legend. Grid visibility
# per-axis is decided by the renderers (value axis only for bar/line).
_LIGHT_BASE = {
    "font.family": _FONTS,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "axes.grid": True,
    "grid.color": "#E5E7EB",
    "grid.linewidth": 0.9,
    "grid.linestyle": "-",
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.spines.left": False,
    "axes.edgecolor": "#D1D5DB",
    "axes.linewidth": 1.0,
    "text.color": "#111827",
    "axes.labelcolor": "#4B5563",
    "xtick.color": "#6B7280",
    "ytick.color": "#6B7280",
    "xtick.major.size": 0,
    "ytick.major.size": 0,
    "font.size": 11,
    "axes.titlesize": 15,
    "axes.titleweight": "bold",
    "axes.titlelocation": "left",
    "axes.titlepad": 16,
    "axes.labelsize": 11,
    "legend.frameon": False,
    "legend.labelcolor": "#374151",
    "lines.linewidth": 2.6,
}

STYLES = {
    "modern": dict(_LIGHT_BASE),
    "dark": {
        **_LIGHT_BASE,
        "figure.facecolor": "#0F172A",
        "axes.facecolor": "#0F172A",
        "grid.color": "#334155",
        "axes.edgecolor": "#475569",
        "text.color": "#E2E8F0",
        "axes.labelcolor": "#CBD5E1",
        "xtick.color": "#94A3B8",
        "ytick.color": "#94A3B8",
        "legend.labelcolor": "#CBD5E1",
    },
    "minimal": {
        **_LIGHT_BASE,
        "axes.grid": False,
    },
    "presentation": {
        **_LIGHT_BASE,
        "font.size": 13.5,
        "axes.titlesize": 19,
        "axes.labelsize": 13.5,
        "xtick.labelsize": 12.5,
        "ytick.labelsize": 12.5,
        "lines.linewidth": 3.2,
    },
}


def _get_colors(series: list, n: int) -> list:
    """Get colors for series, using defaults if not specified."""
    colors = []
    for i in range(n):
        if i < len(series) and series[i].get("color"):
            colors.append(series[i]["color"])
        else:
            colors.append(DEFAULT_COLORS[i % len(DEFAULT_COLORS)])
    return colors


def _visible_colors(args: dict, style_name: str) -> tuple[dict, list[tuple[str, str]]]:
    """``args`` with every given colour that would vanish into the style's
    background (contrast under ``MIN_CONTRAST``) replaced by the first
    default colour no other series uses, and the (name, colour) pairs that
    changed. A colour the parser cannot read goes to matplotlib as given."""
    from colors import contrast_ratio, parse_color
    from results import OpError

    def _hex(value) -> str | None:
        try:
            return parse_color(value, allow_theme=False).hex
        except OpError:
            return None

    background = _hex(STYLES.get(style_name, STYLES["modern"])["figure.facecolor"])
    pie = args.get("chart_type") in ("pie", "doughnut")
    if pie:
        series = args.get("series") or [{}]
        count = len(series[0].get("values") or []) if isinstance(series[0], dict) else 0
        given = list(args.get("colors") or [])
        # The slices past the colours given take the default ones.
        given += [None] * (count - len(given))
        cats = args.get("categories") or []
        names = [str(cats[i]) if i < len(cats) else f"Slice {i + 1}" for i in range(count)]
    else:
        series = args.get("series") or []
        count = len(series)
        given = [s.get("color") if isinstance(s, dict) else None for s in series]
        names = [str(s.get("name", f"Series {i + 1}")) if isinstance(s, dict) else f"Series {i + 1}"
                 for i, s in enumerate(series)]
    final = [given[i] or DEFAULT_COLORS[i % len(DEFAULT_COLORS)] for i in range(count)]
    bad = [i for i in range(count) if given[i] and (h := _hex(given[i])) and background
           and contrast_ratio(h, background) < MIN_CONTRAST]
    if not bad:
        return args, []
    taken = {(_hex(c) or str(c)).upper() for i, c in enumerate(final) if i not in bad}
    changed = []
    for i in bad:
        start = i % len(DEFAULT_COLORS)
        # Every default colour reads on every style's background (a test holds it).
        seen = [c for c in DEFAULT_COLORS[start:] + DEFAULT_COLORS[:start]
                if contrast_ratio(c[1:], background) >= MIN_CONTRAST]
        final[i] = next((c for c in seen if c[1:].upper() not in taken), seen[0])
        taken.add(final[i][1:].upper())
        changed.append((names[i], final[i]))
    if pie:
        return {**args, "colors": final + given[count:]}, changed
    new_series = [dict(s) for s in series]
    for i in bad:
        new_series[i]["color"] = final[i]
    return {**args, "series": new_series}, changed


def _color_note(changed: list[tuple[str, str]]) -> str:
    if not changed:
        return ""
    if len(changed) == 1:
        name, color = changed[0]
        return f" The colour of '{name}' was too close to the background, so it is drawn in {color}."
    names = ", ".join(f"'{n}'" for n, _ in changed[:-1]) + f" and '{changed[-1][0]}'"
    colors = ", ".join(c for _, c in changed[:-1]) + f" and {changed[-1][1]}"
    return f" The colours of {names} were too close to the background, so they are drawn in {colors}."


def _fmt_num(v) -> str:
    """Compact value label: thousands separators, decimals only when needed."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f.is_integer():
        return f"{f:,.0f}"
    return f"{f:,.1f}"


def _value_grid(ax, value_axis: str):
    """Solid gridlines on the value axis only, drawn under the data."""
    ax.grid(axis="x" if value_axis == "y" else "y", visible=False)
    ax.set_axisbelow(True)


# ---------------------------------------------------------------------------
# Chart renderers
# ---------------------------------------------------------------------------


def _render_bar(ax, args: dict, horizontal: bool = False):
    import matplotlib
    import numpy as np

    cats = args.get("categories", [])
    series = args.get("series", [])
    colors = _get_colors(series, len(series))
    n_series = len(series)
    x = np.arange(len(cats))
    width = 0.62 if n_series == 1 else 0.8 / max(n_series, 1)

    # Value labels only where they stay readable: one series, few bars.
    label_bars = n_series == 1 and 0 < len(cats) <= 12
    label_color = matplotlib.rcParams["text.color"]

    for i, s in enumerate(series):
        offset = 0 if n_series == 1 else (i - n_series / 2 + 0.5) * width
        vals = s.get("values", [])
        if horizontal:
            bars = ax.barh(x + offset, vals, width,
                           label=s.get("name", f"Series {i+1}"),
                           color=colors[i], zorder=3)
        else:
            bars = ax.bar(x + offset, vals, width,
                          label=s.get("name", f"Series {i+1}"),
                          color=colors[i], zorder=3)
        if label_bars:
            ax.bar_label(bars, labels=[_fmt_num(v) for v in vals],
                         padding=4, fontsize="small", color=label_color,
                         fontweight="bold")

    if horizontal:
        ax.set_yticks(x)
        ax.set_yticklabels(cats)
        ax.invert_yaxis()  # first category reads at the TOP
        _value_grid(ax, "x")
        if label_bars:
            ax.margins(x=0.10)
    else:
        ax.set_xticks(x)
        ax.set_xticklabels(cats, rotation=45 if len(cats) > 6 else 0, ha="right" if len(cats) > 6 else "center")
        _value_grid(ax, "y")
        if label_bars:
            ax.margins(y=0.12)  # bar sticky-edges keep the baseline pinned at 0


def _render_line(ax, args: dict):
    cats = args.get("categories", [])
    series = args.get("series", [])
    colors = _get_colors(series, len(series))
    markers = args.get("markers", True)

    # End-point value labels read well up to a few series.
    label_ends = 0 < len(series) <= 4

    for i, s in enumerate(series):
        vals = s.get("values", [])
        kw = {"label": s.get("name", f"Series {i+1}"), "color": colors[i],
              "zorder": 3}
        if markers:
            kw["marker"] = "o"
            kw["markersize"] = 6
            kw["markeredgecolor"] = "white"
            kw["markeredgewidth"] = 1.4
        ax.plot(range(len(vals)), vals, **kw)
        if label_ends and vals:
            ax.annotate(_fmt_num(vals[-1]), (len(vals) - 1, vals[-1]),
                        xytext=(8, 0), textcoords="offset points",
                        fontsize="small", fontweight="bold",
                        color=colors[i], va="center")

    if label_ends:
        ax.margins(x=0.06)
    _value_grid(ax, "y")

    if cats:
        ax.set_xticks(range(len(cats)))
        ax.set_xticklabels(cats, rotation=45 if len(cats) > 6 else 0, ha="right" if len(cats) > 6 else "center")


def _render_pie(ax, args: dict, doughnut: bool = False):
    import matplotlib

    series = args.get("series", [{}])
    s = series[0] if series else {}
    vals = s.get("values", [])
    cats = args.get("categories", [f"Slice {i+1}" for i in range(len(vals))])
    colors = _get_colors([{"color": c} for c in (args.get("colors") or [])], len(vals))
    if not colors or len(colors) < len(vals):
        colors = [DEFAULT_COLORS[i % len(DEFAULT_COLORS)] for i in range(len(vals))]

    # The slice edge is the figure background so slices read as separated on
    # dark styles too.
    edge = matplotlib.rcParams["figure.facecolor"]
    wedgeprops = {"edgecolor": edge, "linewidth": 2.5}
    if doughnut:
        wedgeprops["width"] = 0.42

    total = sum(vals) or 1

    def _autopct(pct):
        # Hide labels on slivers where they'd collide with the edge.
        return f"{pct:.0f}%" if pct >= 4 else ""

    wedges, _texts, autotexts = ax.pie(
        vals, colors=colors, autopct=_autopct, startangle=90,
        counterclock=False, pctdistance=0.79 if doughnut else 0.7,
        wedgeprops=wedgeprops,
    )
    for t in autotexts:
        t.set_color("white")
        t.set_fontweight("bold")

    # Doughnut center: show the total for count data. Values that already sum
    # to ~100 (or ~1) are percentages — a "100 total" there is noise.
    if doughnut and not (abs(total - 100) < 1.5 or abs(total - 1) < 0.05):
        ax.text(0, 0.06, _fmt_num(total), ha="center", va="center",
                fontsize=22, fontweight="bold",
                color=matplotlib.rcParams["text.color"])
        ax.text(0, -0.16, "total", ha="center", va="center",
                fontsize=10.5, color=matplotlib.rcParams["xtick.color"])

    # Categories moved off the slices into a side legend — only an explicit
    # legend:false suppresses it.
    if args.get("legend", True):
        ax.legend(wedges, cats, loc="center left", bbox_to_anchor=(0.98, 0.5),
                  handlelength=1.0, handleheight=1.0)
    ax.set_aspect("equal")


def _render_scatter(ax, args: dict):
    series = args.get("series", [])
    colors = _get_colors(series, len(series))

    for i, s in enumerate(series):
        x_vals = s.get("x", s.get("values", []))
        y_vals = s.get("y", [])
        if not y_vals and args.get("categories"):
            y_vals = x_vals
            x_vals = list(range(len(y_vals)))
        sizes = s.get("sizes", 55)
        ax.scatter(x_vals, y_vals, s=sizes, label=s.get("name", f"Series {i+1}"),
                   color=colors[i], alpha=0.8, edgecolors="white",
                   linewidth=0.8, zorder=3)
    ax.set_axisbelow(True)


def _render_area(ax, args: dict):
    cats = args.get("categories", [])
    series = args.get("series", [])
    colors = _get_colors(series, len(series))
    x = range(len(cats)) if cats else None

    for i, s in enumerate(series):
        vals = s.get("values", [])
        xi = x if x and len(vals) == len(cats) else range(len(vals))
        ax.fill_between(xi, vals, alpha=0.25, color=colors[i],
                        label=s.get("name", f"Series {i+1}"), zorder=3)
        ax.plot(xi, vals, color=colors[i], linewidth=2, zorder=3)
    _value_grid(ax, "y")

    if cats:
        ax.set_xticks(range(len(cats)))
        ax.set_xticklabels(cats, rotation=45 if len(cats) > 6 else 0, ha="right" if len(cats) > 6 else "center")


def _render_heatmap(ax, args: dict):
    import numpy as np

    data = args.get("data", [])
    if not data:
        series = args.get("series", [])
        data = [s.get("values", []) for s in series]

    arr = np.array(data, dtype=float)
    cats = args.get("categories", [])
    row_labels = args.get("row_labels", [s.get("name", f"Row {i}") for i, s in enumerate(args.get("series", []))])

    cmap = args.get("colormap", "YlOrRd")
    ax.grid(False)  # gridlines over cells are noise
    im = ax.imshow(arr, cmap=cmap, aspect="auto")
    ax.figure.colorbar(im, ax=ax, shrink=0.8)

    if cats:
        ax.set_xticks(range(len(cats)))
        ax.set_xticklabels(cats, rotation=45, ha="right")
    if row_labels:
        ax.set_yticks(range(len(row_labels)))
        ax.set_yticklabels(row_labels)

    # Annotate cells
    for i in range(arr.shape[0]):
        for j in range(arr.shape[1]):
            val = arr[i, j]
            text_color = "white" if val > (arr.max() + arr.min()) / 2 else "black"
            ax.text(j, i, f"{val:.0f}", ha="center", va="center",
                    color=text_color, fontsize=9)


def _render_histogram(ax, args: dict):
    series = args.get("series", [{}])
    colors = _get_colors(series, len(series))
    bins = int(args.get("bins", 20))

    for i, s in enumerate(series):
        vals = s.get("values", [])
        ax.hist(vals, bins=bins, alpha=0.75, color=colors[i],
                label=s.get("name", f"Series {i+1}"), edgecolor="white",
                zorder=3)
    _value_grid(ax, "y")


CHART_TYPES = (
    "bar", "column", "horizontal_bar", "line", "pie", "doughnut",
    "scatter", "area", "heatmap", "histogram",
)


def _validate_series(chart_type: str, args: dict) -> str | None:
    """Explicit shape validation so a wrong-keyed payload errors loudly
    instead of silently rendering an empty plot.

    Per chart_type — a blanket "every series needs 'values'" would wrongly
    reject two valid shapes the renderers accept: heatmap's top-level 2-D
    ``data`` (no per-series values) and scatter's ``values``-as-x /
    categories fallbacks.
    """
    series = args.get("series") or []

    if chart_type == "heatmap":
        data = args.get("data") or []
        if data:
            if not all(isinstance(r, (list, tuple)) and len(r) for r in data):
                return ("Error: heatmap 'data' must be a non-empty 2-D array "
                        "of numbers (a list of equal-length rows).")
            return None
        if not series:
            return ("Error: heatmap needs a top-level 'data' 2-D array, or "
                    "'series' rows each carrying 'values'.")
        for i, s in enumerate(series):
            if not isinstance(s, dict) or not s.get("values"):
                keys = sorted(s.keys()) if isinstance(s, dict) else type(s).__name__
                return (f"Error: heatmap series[{i}] has no 'values' (got: {keys}). "
                        "Provide per-row 'values' arrays, or a top-level 'data' "
                        "2-D array instead of series.")
        return None

    if not series:
        return f"Error: '{chart_type}' chart needs a non-empty 'series' array."

    if chart_type == "scatter":
        cats = args.get("categories") or []
        for i, s in enumerate(series):
            if not isinstance(s, dict):
                return f"Error: scatter series[{i}] must be an object, got {type(s).__name__}."
            # Mirror the renderer's fallbacks: x ← values, and y ← x with
            # index-x when top-level categories are present.
            x_vals = s.get("x", s.get("values", []))
            y_vals = s.get("y", [])
            if not y_vals and cats:
                y_vals = x_vals
            if not x_vals or not y_vals:
                return (f"Error: scatter series[{i}] needs 'x' + 'y' arrays "
                        f"(got keys: {sorted(s.keys())}). Also accepted: "
                        "'values' as x with a 'y' array, or 'values' plus "
                        "top-level 'categories'.")
        return None

    # bar / column / horizontal_bar / line / area / histogram / pie / doughnut:
    # every series needs non-empty 'values' (pie/doughnut render series[0]
    # only, but a wrong-keyed later series is still a mistake worth naming).
    for i, s in enumerate(series):
        if not isinstance(s, dict) or not s.get("values"):
            keys = sorted(s.keys()) if isinstance(s, dict) else type(s).__name__
            return (f"Error: {chart_type} series[{i}] has no 'values' (got: "
                    f"{keys}). Expected {{'name': str, 'values': [numbers], "
                    "'color'?: str}.")
    return None


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------


CHART_DEADLINE_S = 60.0
SIZE_MIN_IN = 1.0
SIZE_MAX_IN = 40.0
DPI = 150
_CHART_ADVICE = "Draw a simpler chart (fewer points or series, a smaller size)"
_RENDERERS = {
    "bar": _render_bar,
    "column": _render_bar,
    "horizontal_bar": functools.partial(_render_bar, horizontal=True),
    "line": _render_line,
    "pie": _render_pie,
    "doughnut": functools.partial(_render_pie, doughnut=True),
    "scatter": _render_scatter,
    "area": _render_area,
    "heatmap": _render_heatmap,
    "histogram": _render_histogram,
}


def _new_axes(fig_width: float, fig_height: float):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(fig_width, fig_height))
    FigureCanvasAgg(fig)
    return fig, fig.subplots()


def render_png(args: dict, chart_type: str, fig_width: float, fig_height: float, style_name: str) -> bytes | str:
    """Worker core: the chart as PNG bytes, or the error text."""
    import matplotlib

    style_params = STYLES.get(style_name, STYLES["modern"])
    with matplotlib.rc_context(style_params):
        fig, ax = _new_axes(fig_width, fig_height)
        try:
            _RENDERERS[chart_type](ax, args)
        except Exception as exc:  # noqa: BLE001  # matplotlib on the caller's data raises anything from a renderer
            return f"Error rendering {chart_type} chart: {exc}"
        title = args.get("title", "")
        if title:
            ax.set_title(title, pad=15)
        if args.get("x_label"):
            ax.set_xlabel(args["x_label"])
        if args.get("y_label"):
            ax.set_ylabel(args["y_label"])
        # Legend (not for pie/doughnut/heatmap)
        series = args.get("series", [])
        if args.get("legend", True) and chart_type not in ("pie", "doughnut", "heatmap") and len(series) > 1:
            ax.legend(loc="best", framealpha=0.9)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=DPI, bbox_inches="tight", facecolor=fig.get_facecolor(),
                    edgecolor="none")
    return buf.getvalue()


def _size(args: dict, key: str, default: float) -> float:
    value = args.get(key, default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number of inches, not {value!r}") from None
    if not SIZE_MIN_IN <= number <= SIZE_MAX_IN:
        raise ValueError(f"{key} is {number:g} inches; give {SIZE_MIN_IN:g} to {SIZE_MAX_IN:g}")
    return number


async def handle_create_chart(args: dict) -> str:
    """Create a chart and display it inline in the chat."""
    from isolation import run_parse

    chart_type = args.get("chart_type", "bar")
    if chart_type not in CHART_TYPES:
        return (f"Error: Unknown chart type '{chart_type}'. "
                f"Supported: {', '.join(CHART_TYPES)}")
    err = _validate_series(chart_type, args)
    if err:
        return err
    try:
        fig_width, fig_height = _size(args, "width", 10), _size(args, "height", 6)
    except ValueError as exc:
        return f"Error: {exc}."
    title = args.get("title", "")
    save_path = args.get("save_path")
    style = args.get("style", "modern")
    args, changed = _visible_colors({**args, "chart_type": chart_type}, style)
    try:
        rendered = await run_parse(render_png, args, chart_type, fig_width, fig_height, style,
                                   _deadline_at=time.monotonic() + CHART_DEADLINE_S, _advice=_CHART_ADVICE)
    except Exception as exc:  # noqa: BLE001  # the worker's limit or death is the tool's answer
        return f"Error rendering {chart_type} chart: {exc}"
    if isinstance(rendered, str):
        return rendered
    png_bytes = rendered

    # Optionally save to file
    saved_msg = ""
    if save_path:
        try:
            out = await _resolve_path(save_path, writing=True)
            with safe_open_write(out) as fh:
                fh.write(png_bytes)
            saved_msg = f" Saved to: {_to_agents_relative(out)}"
        except Exception as exc:  # noqa: BLE001  # a failed save is reported beside the chart, never a failed tool
            saved_msg = f" Save failed: {exc}"

    # Push inline to dashboard
    caption = f"Chart: {title}" if title else f"{chart_type.replace('_', ' ').title()} chart"
    await _push_image_preview(png_bytes, "image/png", caption)

    return (f"{chart_type} chart created ({int(fig_width * DPI)}x{int(fig_height * DPI)}px)."
            f"{_color_note(changed)}{saved_msg}")
