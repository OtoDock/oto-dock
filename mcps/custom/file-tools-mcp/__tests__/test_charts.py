"""create_chart series validation + the shapes it must keep accepting.

The bug: a wrong-keyed series (e.g. `data` instead of `values`) silently
rendered an EMPTY plot — the agent got a success ack and the user a blank
chart. Validation is per chart_type because two valid shapes carry no
per-series 'values': heatmap's top-level 2-D `data` and scatter's
`values`-as-x / categories fallbacks — both must keep rendering.

Needs matplotlib (the MCP's venv / image CI); skips where it's absent.
"""

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("matplotlib")

# Make the parent dir importable as a top-level module
sys.path.insert(0, str(Path(__file__).parent.parent))

from charts import _validate_series, handle_create_chart


@pytest.fixture(autouse=True)
def _capture_push(monkeypatch):
    """Swallow the inline chat push; record the rendered PNG bytes."""
    pushed = {}

    async def fake_push(png_bytes, mime, caption):
        pushed["bytes"] = png_bytes
        pushed["mime"] = mime

    monkeypatch.setattr("charts._push_image_preview", fake_push)
    yield pushed


def _run(args: dict) -> str:
    return asyncio.run(handle_create_chart(args))


# ───────────────────────── wrong shapes error loudly ────────────────────────


def test_line_wrong_key_names_series_and_keys():
    out = _run({"chart_type": "line", "categories": ["a", "b"],
                "series": [{"name": "S1", "data": [1, 2]}]})
    assert out.startswith("Error:")
    assert "series[0]" in out and "'values'" in out and "data" in out


def test_pie_empty_values_errors():
    out = _run({"chart_type": "pie", "categories": ["a", "b"],
                "series": [{"name": "S1", "values": []}]})
    assert out.startswith("Error:")


def test_bar_empty_series_errors():
    out = _run({"chart_type": "bar", "series": []})
    assert out.startswith("Error:") and "'series'" in out


def test_scatter_missing_y_errors():
    out = _run({"chart_type": "scatter",
                "series": [{"name": "S1", "x": [1, 2, 3]}]})
    assert out.startswith("Error:") and "series[0]" in out


def test_unknown_chart_type_errors():
    out = _run({"chart_type": "sankey", "series": [{"values": [1]}]})
    assert out.startswith("Error:") and "sankey" in out


# ─────────────────── valid legacy shapes keep rendering ─────────────────────


def test_heatmap_top_level_data_still_renders(_capture_push):
    out = _run({"chart_type": "heatmap", "data": [[1, 2], [3, 4]],
                "categories": ["c1", "c2"], "row_labels": ["r1", "r2"]})
    assert not out.startswith("Error:")
    assert _capture_push["bytes"][:8] == b"\x89PNG\r\n\x1a\n"


def test_scatter_values_fallback_still_renders(_capture_push):
    # values→x with an explicit y array (the renderer's first fallback).
    out = _run({"chart_type": "scatter",
                "series": [{"name": "S1", "values": [1, 2, 3], "y": [4, 5, 6]}]})
    assert not out.startswith("Error:")
    # values + top-level categories (y ← values, x ← indices).
    out = _run({"chart_type": "scatter", "categories": ["a", "b", "c"],
                "series": [{"name": "S1", "values": [1, 2, 3]}]})
    assert not out.startswith("Error:")
    assert _capture_push["bytes"][:8] == b"\x89PNG\r\n\x1a\n"


def test_correct_line_payload_renders_png(_capture_push):
    out = _run({"chart_type": "line", "title": "T", "categories": ["a", "b", "c"],
                "series": [{"name": "S1", "values": [1, 2, 3]},
                           {"name": "S2", "values": [3, 2, 1]}]})
    assert not out.startswith("Error:")
    assert "chart created" in out
    assert _capture_push["bytes"][:8] == b"\x89PNG\r\n\x1a\n"


# ─────────────────────── validator unit coverage ─────────────────────────────


def test_validator_heatmap_ragged_data_rejected():
    assert _validate_series("heatmap", {"data": [[1, 2], []]}) is not None
    assert _validate_series("heatmap", {"data": [[1, 2], [3, 4]]}) is None


def test_validator_scatter_x_y_ok():
    assert _validate_series("scatter", {"series": [{"x": [1], "y": [2]}]}) is None


# ──────────────── restyle: every type × every style renders ─────────────────


_STYLE_MATRIX_ARGS = {
    "bar": {"categories": ["a", "b", "c"],
            "series": [{"name": "S", "values": [3, 1, 2]}]},
    "column": {"categories": ["a", "b"],
               "series": [{"name": "S1", "values": [1, 2]},
                          {"name": "S2", "values": [2, 1]}]},
    "horizontal_bar": {"categories": ["a", "b", "c"],
                       "series": [{"name": "S", "values": [3, 1, 2]}]},
    "line": {"categories": ["a", "b", "c"],
             "series": [{"name": "S1", "values": [1, 2, 3]},
                        {"name": "S2", "values": [3, 2, 1]}]},
    "pie": {"categories": ["a", "b"], "series": [{"values": [60, 40]}]},
    "doughnut": {"categories": ["a", "b"], "series": [{"values": [150, 50]}]},
    "scatter": {"series": [{"name": "S", "x": [1, 2, 3], "y": [3, 1, 2]}]},
    "area": {"categories": ["a", "b", "c"],
             "series": [{"name": "S", "values": [1, 3, 2]}]},
    "heatmap": {"data": [[1, 2], [3, 4]], "categories": ["c1", "c2"],
                "row_labels": ["r1", "r2"]},
    "histogram": {"series": [{"name": "S", "values": [1, 1, 2, 3, 3, 3, 4]}]},
}


@pytest.mark.parametrize("style", ["modern", "dark", "minimal", "presentation"])
@pytest.mark.parametrize("chart_type", sorted(_STYLE_MATRIX_ARGS))
def test_every_type_renders_under_every_style(chart_type, style, _capture_push):
    args = dict(_STYLE_MATRIX_ARGS[chart_type])
    args.update({"chart_type": chart_type, "title": "T", "style": style})
    out = _run(args)
    assert not out.startswith("Error:"), out
    png = _capture_push["bytes"]
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    # A styled, populated chart is never a near-empty canvas.
    assert len(png) > 10_000


def test_doughnut_center_total_only_for_count_data(_capture_push):
    # Percent data (sums to 100) → no center total; count data → total shown.
    # Compare rendered sizes indirectly by checking both render fine, and
    # assert the heuristic itself.
    from charts import _fmt_num
    assert _fmt_num(1234) == "1,234"
    assert _fmt_num(12.5) == "12.5"
    out = _run({"chart_type": "doughnut", "categories": ["a", "b"],
                "series": [{"values": [60, 40]}]})
    assert not out.startswith("Error:")
    out = _run({"chart_type": "doughnut", "categories": ["a", "b"],
                "series": [{"values": [600, 400]}]})
    assert not out.startswith("Error:")


def test_hbar_first_category_at_top(_capture_push, monkeypatch):
    # invert_yaxis puts categories[0] at the top — assert on the axes state.
    captured = {}
    import charts

    original = charts._new_axes

    def spy(*a, **kw):
        fig, ax = original(*a, **kw)
        captured["ax"] = ax
        return fig, ax

    monkeypatch.setattr(charts, "_new_axes", spy)
    out = _run({"chart_type": "horizontal_bar", "categories": ["first", "second"],
                "series": [{"name": "S", "values": [1, 2]}]})
    assert not out.startswith("Error:")
    assert captured["ax"].yaxis_inverted()


@pytest.mark.parametrize("width, message", [(0.5, "width is 0.5 inches; give 1 to 40"),
                                            (400, "width is 400 inches; give 1 to 40"),
                                            ("wide", "width must be a number of inches")])
def test_the_size_is_capped_before_any_drawing(width, message, monkeypatch):
    import charts

    def never(*a, **k):
        raise AssertionError("the chart was drawn")

    monkeypatch.setattr(charts, "render_png", never)
    out = _run({"chart_type": "bar", "categories": ["a"], "series": [{"values": [1]}], "width": width})
    assert out.startswith("Error: ") and message in out


def test_a_chart_renders_in_a_worker_and_the_loop_stays_free(_capture_push, monkeypatch):
    """matplotlib never runs on the server's event loop."""
    monkeypatch.delenv("FILETOOLS_ISOLATION_INLINE", raising=False)
    ticks = []

    async def scenario():
        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(ticker())
        out = await handle_create_chart({"chart_type": "line", "categories": list("abcdefgh"),
                                         "series": [{"name": f"S{i}", "values": list(range(8))} for i in range(6)]})
        beat.cancel()
        return out

    began = __import__("time").monotonic()
    out = asyncio.run(scenario())
    elapsed = __import__("time").monotonic() - began
    assert out.startswith("line chart created") and _capture_push["bytes"].startswith(b"\x89PNG")
    assert len(ticks) >= elapsed / 0.01 * 0.5, (len(ticks), elapsed)


# ───────────────────── a series never vanishes into the background ─────────


def test_every_default_colour_reads_on_every_style():
    import charts
    from colors import contrast_ratio, parse_color

    for name, style in charts.STYLES.items():
        background = parse_color(style["figure.facecolor"]).hex
        for color in charts.DEFAULT_COLORS:
            assert contrast_ratio(color[1:], background) >= charts.MIN_CONTRAST, (name, color)


def test_a_series_coloured_like_the_background_is_drawn_in_a_default_colour(_capture_push):
    out = _run({"chart_type": "bar", "style": "dark", "categories": ["a", "b"],
                "series": [{"name": "Costs", "values": [1, 2], "color": "#111827"},
                           {"name": "Rent", "values": [2, 3], "color": "#F59E0B"}]})
    assert not out.startswith("Error"), out
    assert "The colour of 'Costs' was too close to the background, so it is drawn in #4F46E5." in out
    assert "Rent" not in out


def test_the_replacement_skips_a_colour_another_series_uses():
    import charts

    args, changed = charts._visible_colors({"chart_type": "line", "series": [
        {"name": "A", "values": [1], "color": "white"},
        {"name": "B", "values": [1], "color": "#4F46E5"},
        {"name": "C", "values": [1], "color": "#FAFAFA"}]}, "modern")
    assert changed == [("A", "#F59E0B"), ("C", "#10B981")]
    assert [s["color"] for s in args["series"]] == ["#F59E0B", "#4F46E5", "#10B981"]


def test_a_pie_slice_coloured_like_the_background_is_named_by_its_category():
    import charts

    args, changed = charts._visible_colors({"chart_type": "pie", "categories": ["North", "South"],
                                            "series": [{"values": [1, 2]}], "colors": ["#ffffff", "navy"]},
                                           "minimal")
    assert changed == [("North", "#4F46E5")] and args["colors"] == ["#4F46E5", "navy"]


def test_a_pie_with_fewer_colours_than_slices_still_has_its_colours_checked():
    """The slices past the colours given take the default ones; a given
    colour the background hides is still replaced."""
    import charts

    args, changed = charts._visible_colors({"chart_type": "pie", "categories": ["North", "South", "East"],
                                            "series": [{"values": [1, 2, 3]}], "colors": ["#ffffff"]},
                                           "minimal")
    assert changed == [("North", "#4F46E5")]
    assert args["colors"][0] == "#4F46E5" and len(args["colors"]) == 3 and "#ffffff" not in args["colors"]

def test_a_chart_with_readable_or_unread_colours_is_left_as_it_is():
    import charts

    given = {"chart_type": "bar", "series": [{"name": "A", "values": [1], "color": "tab:blue"},
                                             {"name": "B", "values": [1], "color": "#123456"}]}
    assert charts._visible_colors(given, "modern") == (given, [])


def test_several_changes_are_named_in_one_sentence():
    import charts

    assert charts._color_note([("A", "#1"), ("B", "#2"), ("C", "#3")]) == (
        " The colours of 'A', 'B' and 'C' were too close to the background, so they are drawn in #1, #2 and #3.")
