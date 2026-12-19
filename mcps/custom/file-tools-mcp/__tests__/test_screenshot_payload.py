"""screenshot_document payload discipline: dpi-aware long-edge cap, content-
driven encoding (text layer → PNG, scanned → JPEG), and the total-budget
truncation note. Fixtures are built with fitz only — LibreOffice is in
the image alone.
"""

import asyncio
import base64
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import fitz
import pytest
from PIL import Image

import pdf as pdf_mod


async def _ident(p, writing=False, **kw):
    return p


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setattr(pdf_mod, "_resolve_path", _ident)
    monkeypatch.setattr("shared._resolve_path", _ident)


def _text_pdf(path: Path, pages: int = 1, width: float = 595,
              height: float = 842) -> None:
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=width, height=height)
        page.insert_text((72, 72), f"Hello page {i + 1}", fontsize=14)
    doc.save(str(path))
    doc.close()


def _scanned_pdf(path: Path) -> None:
    # A page whose only content is a full-bleed raster — no text layer.
    doc = fitz.open()
    page = doc.new_page()
    src = fitz.open()
    sp = src.new_page(width=200, height=200)
    sp.insert_text((20, 100), "raster me", fontsize=20)
    pix = sp.get_pixmap(matrix=fitz.Matrix(2, 2))
    page.insert_image(page.rect, pixmap=pix)
    src.close()
    doc.save(str(path))
    doc.close()


def _run(path, **args):
    return asyncio.run(
        pdf_mod.handle_screenshot_document({"path": str(path), **args})
    )


def _img_size(item) -> tuple[int, int]:
    return Image.open(io.BytesIO(base64.b64decode(item.data))).size


def test_text_page_stays_png(tmp_path):
    f = tmp_path / "t.pdf"
    _text_pdf(f)
    items = _run(f, dpi=150)
    assert items[0].mimeType == "image/png"


def test_low_dpi_cap_bites_on_oversize_page(tmp_path):
    # 2000pt-wide page at 150 dpi would be ~4167 px — capped to 2000.
    f = tmp_path / "wide.pdf"
    _text_pdf(f, width=2000, height=1000)
    items = _run(f, dpi=150)
    assert max(_img_size(items[0])) <= 2000


def test_high_dpi_a4_passes_untouched(tmp_path):
    # A4 at 300 dpi ≈ 2481×3508 px — the documented handwriting remedy must
    # come through at full resolution.
    f = tmp_path / "a4.pdf"
    _text_pdf(f)
    items = _run(f, dpi=300)
    assert max(_img_size(items[0])) >= 3500


def test_scanned_page_encodes_jpeg(tmp_path):
    f = tmp_path / "s.pdf"
    _scanned_pdf(f)
    items = _run(f, dpi=150)
    assert items[0].mimeType == "image/jpeg"


def test_total_budget_truncates_with_note(tmp_path, monkeypatch):
    f = tmp_path / "m.pdf"
    _text_pdf(f, pages=4)
    monkeypatch.setattr(pdf_mod, "_SCREENSHOT_TOTAL_BYTES", 1)
    items = _run(f, pages="all", dpi=150)
    # The first page always renders (never an empty result); the summary
    # names the truncation instead of silently dropping pages.
    assert items[0].mimeType.startswith("image/")
    assert "budget" in items[-1].text


def test_the_pages_stop_in_time_and_name_the_rest(tmp_path, monkeypatch):
    """Past the call's budget no further page is drawn: the call keeps the
    first and names the pages left as the pages argument takes them."""
    f = tmp_path / "long.pdf"
    _text_pdf(f, pages=6)
    monkeypatch.setattr(pdf_mod, "PIPELINE_BUDGET_S", pdf_mod._SCREENSHOT_SEND_S - 1)
    out = _run(f, pages="1-3,5")
    images = [c for c in out if c.type == "image"]
    text = out[-1].text
    assert len(images) == 1 and "Page 1:" in text and "Page 2:" not in text
    assert "(stopped before page 2 so the call ends in time: ask for pages '2-3,5' in another call)" in text


def test_a_call_with_no_time_left_says_why_no_page_was_drawn(tmp_path, monkeypatch):
    """When opening the document used the call's time, the answer says so,
    never that the server is busy."""
    f = tmp_path / "slow.html"
    f.write_text("<h1>Report</h1><p>One page.</p>")
    monkeypatch.setattr(pdf_mod, "PIPELINE_BUDGET_S", pdf_mod._SCREENSHOT_FIRST_PAGE_S - 1)
    out = _run(f, pages="1")
    assert [c.type for c in out] == ["text"]
    assert out[0].text == ("Opening slow.html took all the time this call has, so no page was drawn. Convert it "
                           "to PDF with convert_document first, then take the screenshot of the PDF.")

def test_a_call_with_time_draws_every_page_it_was_asked_for(tmp_path):
    f = tmp_path / "short.pdf"
    _text_pdf(f, pages=3)
    out = _run(f, pages="1-3")
    assert len([c for c in out if c.type == "image"]) == 3 and "stopped before" not in out[-1].text


def test_the_page_ranges_read_as_a_pages_argument():
    assert pdf_mod._page_ranges([0, 1, 2, 5], as_spec=True) == "1-3,6"
    assert pdf_mod._page_ranges([0, 1, 2, 5]) == "1–3, 6"


def test_the_conversion_gets_the_call_s_end(tmp_path, monkeypatch):
    import time

    seen = {}

    async def to_pdf(path, *, out_dir, deadline=None, **kw):
        seen["deadline"] = deadline
        raise RuntimeError("no engine here")

    monkeypatch.setattr(pdf_mod.render_engine, "to_pdf", to_pdf)
    f = tmp_path / "memo.docx"
    f.write_bytes(b"PK")
    began = time.monotonic()
    out = _run(f)
    assert "no engine here" in out[-1].text
    assert began + pdf_mod.PIPELINE_BUDGET_S - 1 <= seen["deadline"] <= time.monotonic() + pdf_mod.PIPELINE_BUDGET_S
