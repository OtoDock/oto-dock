"""edit_image takes a picture of any mode: every operation but the geometric
ones runs on its working mode (RGB, or RGBA with transparency), the alpha is
never a tone, the save puts the picture in a mode its format keeps, and the
chat's preview takes every mode. remove_background cuts inside a rectangle
and keeps the picture's size."""

import asyncio
import io
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import images

pytestmark = pytest.mark.image

np = pytest.importorskip("numpy")
pytest.importorskip("PIL")

# One call of every operation that is not geometric, with keys that move it.
_PIXEL_OPS = [
    {"op": "exposure", "gamma": 1.3}, {"op": "highlights", "amount": -60}, {"op": "shadows", "amount": 60},
    {"op": "whites", "level": 30}, {"op": "blacks", "level": -30}, {"op": "brightness", "factor": 1.2},
    {"op": "contrast", "factor": 1.2}, {"op": "clarity", "amount": 30}, {"op": "dehaze", "strength": 0.5},
    {"op": "saturation", "factor": 1.2}, {"op": "color_temperature", "temperature": 6500},
    {"op": "grayscale"}, {"op": "sepia"}, {"op": "invert"},
    {"op": "split_tone", "shadows": {"hue": 220, "saturation": 40, "strength": 0.1}},
    {"op": "hsl_adjust", "blue": {"saturation": -20}}, {"op": "sharpness", "factor": 1.3},
    {"op": "denoise", "strength": 2}, {"op": "blur", "radius": 1}, {"op": "sharpen"}, {"op": "edge_enhance"},
    {"op": "auto_enhance"}, {"op": "add_border", "width": 2}, {"op": "add_watermark", "text": "x"},
    {"op": "blur_region", "x": 1, "y": 1, "width": 8, "height": 8},
]


async def _ident(p, writing=False, **kw):
    return p


async def _nothing(*a, **k):
    return None


@pytest.fixture
def previews(monkeypatch, tmp_path):
    shown: list[bytes] = []

    async def _push(data, mime, caption=""):
        shown.append(data)

    monkeypatch.setenv("FILETOOLS_WRITE_ROOT", str(tmp_path))
    monkeypatch.setattr(images, "_resolve_path", _ident)
    monkeypatch.setattr(images, "_notify_file_written", _nothing)
    monkeypatch.setattr(images, "_push_image_preview", _push)
    monkeypatch.setattr(images, "_to_agents_relative", lambda p: p)
    return shown


def _picture(mode: str):
    from PIL import Image

    ramp = np.tile(np.linspace(0, 1, 24), (16, 1))
    if mode == "I;16":
        return Image.fromarray((ramp * 60000).astype(np.uint16))
    if mode == "I":
        return Image.fromarray((ramp * 60000).astype(np.int32))
    if mode == "F":
        return Image.fromarray(ramp.astype(np.float32), "F")
    grey = Image.fromarray((ramp * 255).astype(np.uint8), "L")
    if mode == "1":
        return grey.convert("1")
    if mode == "L":
        return grey
    if mode == "LA":
        return Image.merge("LA", (grey, Image.new("L", grey.size, 200)))
    if mode == "RGBA":
        rgba = grey.convert("RGBA")
        rgba.putalpha(Image.new("L", grey.size, 200))
        return rgba
    if mode == "P":
        p = grey.convert("RGB").quantize(8)
        p.info["transparency"] = 0
        return p
    if mode == "CMYK":
        return grey.convert("RGB").convert("CMYK")
    if mode == "LAB":
        return Image.merge("LAB", (grey, Image.new("L", grey.size, 128), Image.new("L", grey.size, 160)))
    raise AssertionError(mode)


def _edit(tmp_path, mode, ops, out_name):
    src = tmp_path / f"src-{mode.replace(';', '')}.{'tif' if mode in ('I', 'F', 'CMYK', 'LAB') else 'png'}"
    _picture(mode).save(src)
    out = tmp_path / out_name
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": ops}))
    return text, out


@pytest.mark.parametrize("mode", ["1", "L", "LA", "RGBA", "P", "I;16", "I", "F", "CMYK"])
@pytest.mark.parametrize("op", _PIXEL_OPS, ids=lambda o: o["op"])
def test_every_operation_takes_every_mode(previews, tmp_path, mode, op):
    from PIL import Image

    text, out = _edit(tmp_path, mode, [op], "out.png")
    assert not text.startswith("Error") and "Nothing saved" not in text, text
    assert previews, "the chat got no preview"
    assert Image.open(io.BytesIO(previews[-1])).mode == "RGB"
    saved = Image.open(out)
    if mode in ("LA", "RGBA", "P"):
        # An alpha is never a tone: the edit leaves it as it was, and a
        # border or a watermark only adds to it.
        alpha = np.asarray(saved.convert("RGBA").getchannel("A"), dtype=int)
        want = np.asarray(images.working(_picture(mode)).getchannel("A"), dtype=int)
        if op["op"] == "add_border":
            width = op["width"]
            assert (alpha[width:-width, width:-width] == want).all()
        elif op["op"] == "add_watermark":
            assert (alpha >= want).all()
        else:
            assert (alpha == want).all(), op


def test_a_grey_picture_stays_grey_and_keeps_its_transparency(previews, tmp_path):
    from PIL import Image

    _, out = _edit(tmp_path, "L", [{"op": "shadows", "amount": 60}], "grey.png")
    assert Image.open(out).mode == "L"
    _, out = _edit(tmp_path, "LA", [{"op": "highlights", "amount": -60}], "grey-alpha.png")
    saved = Image.open(out)
    assert saved.mode == "LA" and (np.asarray(saved)[..., 1] == 200).all()


def test_a_colour_edit_of_a_grey_picture_saves_colour(previews, tmp_path):
    from PIL import Image

    _, out = _edit(tmp_path, "L", [{"op": "sepia"}], "sepia.png")
    assert Image.open(out).mode == "RGB"


def test_a_cmyk_picture_an_edit_touches_comes_back_rgb_and_a_turn_keeps_its_ink(previews, tmp_path):
    from PIL import Image

    _, out = _edit(tmp_path, "CMYK", [{"op": "whites", "level": -60}], "toned.jpg")
    assert Image.open(out).mode == "RGB"
    _, out = _edit(tmp_path, "CMYK", [{"op": "flip"}], "turned.jpg")
    assert Image.open(out).mode == "CMYK"


def test_a_jpeg_of_a_transparent_picture_is_flattened_on_white_and_says_so(previews, tmp_path):
    from PIL import Image

    text, out = _edit(tmp_path, "LA", [{"op": "contrast", "factor": 1.1}], "flat.jpg")
    assert images.FLATTENED in text
    assert Image.open(out).mode in ("L", "RGB")


def test_a_deep_grey_picture_keeps_its_bits_through_a_turn_and_says_when_it_loses_them(previews, tmp_path):
    from PIL import Image

    text, out = _edit(tmp_path, "I;16", [{"op": "rotate", "degrees": 90}], "turned.png")
    assert images.EIGHT_BIT not in text
    assert np.asarray(Image.open(out)).max() > 255
    text, out = _edit(tmp_path, "I;16", [{"op": "exposure", "gamma": 1.2}], "toned.png")
    assert images.EIGHT_BIT in text
    assert Image.open(out).mode == "L"


def test_a_deep_grey_picture_shows_its_tones_in_the_preview(previews, tmp_path):
    from PIL import Image

    _edit(tmp_path, "I;16", [{"op": "flip"}], "flip.png")
    shown = np.asarray(Image.open(io.BytesIO(previews[-1])).convert("L"), dtype=int)
    # 0..60000 of 65535 reads as dark to light, never as all white.
    assert shown.min() < 20 and 200 < shown.max() < 245


def test_a_transparent_part_shows_on_a_checkerboard(previews, tmp_path):
    from PIL import Image

    src = tmp_path / "cut.png"
    Image.new("RGBA", (32, 32), (0, 0, 0, 0)).save(src)
    asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(tmp_path / "o.png"),
                                          "operations": [{"op": "flip"}]}))
    shown = np.asarray(Image.open(io.BytesIO(previews[-1])).convert("L"), dtype=int)
    assert shown.min() > 200   # light squares, not the black the pixels hold


# ─────────────────────────── remove_background in a rectangle ──────────────


def _left_half_is_background(img):
    """A stand-in for the model: the left half of what it is given is
    background (transparent), the right half the subject."""
    rgba = img.convert("RGBA")
    alpha = np.full((rgba.height, rgba.width), 255, dtype=np.uint8)
    alpha[:, : rgba.width // 2] = 0
    from PIL import Image

    rgba.putalpha(Image.fromarray(alpha, "L"))
    return rgba


def test_a_rectangle_cuts_inside_it_and_keeps_the_photo_s_size(previews, tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(images, "_segment", _left_half_is_background)
    src = tmp_path / "photo.png"
    Image.new("RGB", (40, 30), (90, 120, 200)).save(src)
    out = tmp_path / "cut.png"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [
        {"op": "remove_background", "x": 10, "y": 5, "width": 20, "height": 10}]}))
    assert not text.startswith("Error"), text
    saved = Image.open(out)
    assert saved.size == (40, 30) and saved.mode == "RGBA"
    alpha = np.asarray(saved.getchannel("A"))
    assert (alpha[5:15, 20:30] == 255).all()        # the subject, the right half of the rectangle
    assert (alpha[5:15, 10:20] == 0).all()          # the background inside the rectangle
    assert alpha[:5].max() == 0 and alpha[15:].max() == 0 and alpha[:, :10].max() == 0 and alpha[:, 30:].max() == 0


def test_a_rectangle_with_a_colour_fills_the_rest_with_it(previews, tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(images, "_segment", _left_half_is_background)
    src = tmp_path / "photo.png"
    Image.new("RGB", (40, 30), (90, 120, 200)).save(src)
    out = tmp_path / "white.png"
    asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [
        {"op": "remove_background", "left": 10, "top": 5, "right": 30, "bottom": 15, "background_color": "white"}]}))
    arr = np.asarray(Image.open(out).convert("RGB"))
    assert tuple(arr[0, 0]) == (255, 255, 255) and tuple(arr[10, 25]) == (90, 120, 200)


def test_a_rectangle_outside_the_picture_is_refused(previews, tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(images, "_segment", _left_half_is_background)
    src = tmp_path / "photo.png"
    Image.new("RGB", (40, 30)).save(src)
    out = tmp_path / "none.png"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [
        {"op": "remove_background", "x": 50, "y": 50, "width": 10, "height": 10}]}))
    assert "leaves no pixel" in text and not out.exists()


def _see_through(mode: str):
    """A picture whose left half is fully transparent and right half opaque."""
    from PIL import Image

    if mode == "P":
        p = Image.new("P", (24, 16), 0)
        p.putpalette([0, 0, 0, 200, 90, 40])
        p.paste(1, (12, 0, 24, 16))
        p.info["transparency"] = 0
        return p
    arr = np.zeros((16, 24, 4), np.uint8)
    arr[:, 12:] = (200, 90, 40, 255)
    rgba = Image.fromarray(arr, "RGBA")
    return rgba.convert("LA") if mode == "LA" else rgba


@pytest.mark.parametrize("op", [{"op": "flip"}, {"op": "contrast", "factor": 1.1}], ids=["turn", "tone"])
@pytest.mark.parametrize("fmt", ["png", "webp", "gif", "tif", "jpg", "bmp"])
@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
def test_every_format_keeps_the_transparency_it_can(previews, tmp_path, mode, fmt, op):
    """PNG, WebP, GIF and TIFF keep a transparent half transparent. JPEG and
    BMP keep none: the picture is put on white and the answer says so."""
    from PIL import Image

    src = tmp_path / "see-through.png"
    _see_through(mode).save(src)
    out = tmp_path / f"out.{fmt}"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [op]}))
    assert "Nothing saved" not in text, text
    saved = Image.open(out)
    rgba = np.asarray(saved.convert("RGBA"), dtype=int)
    if fmt in ("jpg", "bmp"):
        assert images.FLATTENED in text
        assert (rgba[..., 3] == 255).all() and (rgba[..., :3] >= 250).all(axis=2).mean() > 0.4
    else:
        assert images.FLATTENED not in text
        hidden = (rgba[..., 3] <= 8).mean()
        assert 0.4 <= hidden <= 0.6 and (rgba[..., 3] >= 247).mean() >= 0.4


@pytest.mark.parametrize("mode", ["I", "F", "CMYK", "LAB"])
def test_a_deep_grey_or_print_picture_turned_saves_as_png(previews, tmp_path, mode):
    """A 32-bit grey picture keeps more than 8 bits (16), a CMYK or LAB one
    becomes RGB: a PNG takes neither as it is."""
    from PIL import Image

    text, out = _edit(tmp_path, mode, [{"op": "rotate", "degrees": 90}], "turned.png")
    assert "Nothing saved" not in text and not text.startswith("Error"), text
    saved = Image.open(out)
    if mode in ("I", "F"):
        assert saved.mode.startswith("I;16") and images.EIGHT_BIT not in text
        values = np.asarray(saved, dtype=int)
        assert values.max() >= 59000 and values.min() == 0
    else:
        assert saved.mode == "RGB"


@pytest.mark.parametrize(("values", "kind"), [(np.linspace(0, 4095, 24), "12 bits in 16"),
                                              (np.linspace(0, 255, 24), "8 bits in 32")])
@pytest.mark.parametrize("op", [{"op": "exposure", "gamma": 1.0}, {"op": "flip"}], ids=["tone", "turn"])
def test_a_deep_grey_picture_is_read_by_its_own_range(previews, tmp_path, values, kind, op):
    """A grey picture that fills less than its container keeps its tones in
    8 bits: never near black."""
    from PIL import Image

    plane = np.tile(values, (16, 1))
    src = tmp_path / "deep.tif"
    picture = Image.fromarray(plane.astype(np.uint16)) if kind == "12 bits in 16" else \
        Image.fromarray(plane.astype(np.int32))
    picture.save(src)
    out = tmp_path / "deep.jpg"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [op]}))
    assert images.EIGHT_BIT in text
    grey = np.asarray(Image.open(out).convert("L"), dtype=int)
    assert grey.max() >= 245 and grey.min() <= 10


@pytest.mark.parametrize("operation", ["blur_region", "remove_background"])
def test_a_rectangle_mixing_the_two_key_sets_is_refused(previews, tmp_path, monkeypatch, operation):
    from PIL import Image

    monkeypatch.setattr(images, "_segment", _left_half_is_background)
    src = tmp_path / "photo.png"
    Image.new("RGB", (40, 30), (90, 120, 200)).save(src)
    out = tmp_path / "mixed.png"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out), "operations": [
        {"op": operation, "left": 10, "top": 5, "width": 8, "height": 6}]}))
    assert "mixes x, y, width and height with left, top, right and bottom" in text
    assert not out.exists()


def test_analyze_counts_only_what_a_cut_out_shows(previews, tmp_path):
    """A grey subject on hidden black reads as grey: the hidden pixels are no
    tone, as in the Tone check."""
    from PIL import Image

    arr = np.zeros((40, 40, 4), np.uint8)
    arr[:, 20:] = (180, 180, 180, 255)
    src = tmp_path / "cut-out.png"
    Image.fromarray(arr, "RGBA").save(src)
    text = asyncio.run(images.handle_analyze_image({"path": str(src)}))
    assert "Crushed" not in text
    median = re.search(r"[Mm]edian[^0-9]*(\d+)", text)
    assert median and int(median.group(1)) >= 170, text


_FLIP = {"op": "flip"}
# The darkest quarter of a 24-column ramp: its brightest value is a quarter
# of the ramp's, so the crop fills a narrower range than its source.
_DARK_QUARTER = {"op": "crop", "left": 0, "top": 0, "right": 6, "bottom": 16}
_DARK_TWELFTH = {"op": "crop", "left": 0, "top": 0, "right": 2, "bottom": 16}


@pytest.mark.parametrize(("values", "kind", "op", "fmt", "read", "eight"), [
    (np.linspace(0, 900, 24), "16", _FLIP, "jpg", "0 to 1023 (10 bits)", True),
    (np.linspace(0, 4095, 24), "16", _FLIP, "jpg", "0 to 4095 (12 bits)", True),
    (np.linspace(0, 65535, 24), "16", _FLIP, "png", None, False),
    (np.linspace(0, 4095, 24), "32", _FLIP, "png", "0 to 4095 (12 bits)", False),
    (np.linspace(0, 4095, 24), "32", _FLIP, "tif", None, False),
    (np.linspace(0, 4095, 24), "16", _DARK_QUARTER, "jpg", "0 to 1023 (10 bits)", True),
    (np.linspace(0, 65535, 24), "32", _DARK_TWELFTH, "png", "0 to 4095 (12 bits)", False),
])
def test_the_answer_says_which_range_a_deep_grey_picture_was_read_in(previews, tmp_path, values, kind, op, fmt,
                                                                       read, eight):
    """A deep grey picture rescaled by its own range says which range was
    read, so a person can tell a dark picture that truly fills 16 bits came
    out brighter. The range is the picture's as the save finds it, after a
    crop. One kept as it is says nothing."""
    from PIL import Image

    plane = np.tile(values, (16, 1))
    src = tmp_path / "deep.tif"
    (Image.fromarray(plane.astype(np.uint16)) if kind == "16" else Image.fromarray(plane.astype(np.int32))).save(src)
    out = tmp_path / f"turned.{fmt}"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out),
                                                 "operations": [op]}))
    assert (images.EIGHT_BIT in text) is eight
    if read is None:
        assert "was read as" not in text
    else:
        assert images.RANGE_READ.format(range=read) in text


def _big_endian_ramp(path, top=4095):
    """A 16-bit grey TIFF in big-endian order, a ramp from 0 to ``top`` over
    24 columns: Pillow opens it as ``I;16B``."""
    from PIL import Image

    plane = np.tile(np.linspace(0, top, 24), (16, 1)).astype(">u2")
    Image.frombytes("I;16B", (24, 16), plane.tobytes()).save(path)
    with Image.open(path) as opened:
        assert opened.mode == "I;16B"
    return plane.astype(np.int64)


def test_a_big_endian_16_bit_grey_picture_turned_to_png_keeps_its_values(previews, tmp_path):
    """Turned and saved as PNG, a big-endian 16-bit grey picture stays 16
    bits with its own values, says nothing of a range, and its chat preview
    shows the ramp, not white."""
    from PIL import Image

    src = tmp_path / "scan.tif"
    plane = _big_endian_ramp(src)
    out = tmp_path / "turned.png"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out),
                                                 "operations": [{"op": "rotate", "degrees": 90}]}))
    with Image.open(out) as saved:
        assert saved.mode == "I;16", text
        assert (np.asarray(saved).astype(np.int64) == np.rot90(plane, -1)).all()
    assert images.EIGHT_BIT not in text and "was read as" not in text
    shown = np.asarray(Image.open(io.BytesIO(previews[-1])).convert("L"), dtype=np.float64)
    assert 90 < shown.mean() < 165, shown.mean()


def test_a_big_endian_16_bit_grey_picture_resized_to_jpeg_is_read_by_its_range(previews, tmp_path):
    """Resized and saved as JPEG, a big-endian 16-bit grey picture is
    rescaled by its own range, its tones in order, and the answer says both
    that it has 8 bits now and which range was read."""
    from PIL import Image

    src = tmp_path / "scan.tif"
    _big_endian_ramp(src)
    out = tmp_path / "small.jpg"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out),
                                                 "operations": [{"op": "resize", "width": 12, "height": 8,
                                                                 "maintain_aspect": False}]}))
    assert images.EIGHT_BIT in text
    assert images.RANGE_READ.format(range="0 to 4095 (12 bits)") in text
    with Image.open(out) as saved:
        row = np.asarray(saved.convert("L"), dtype=np.int64)[4]
    assert (np.diff(row) >= -3).all() and row[0] < 40 and row[-1] > 215, row


def test_a_big_endian_16_bit_grey_picture_through_a_tone_edit_reads_its_range_once(previews, tmp_path):
    """A tone edit reads a big-endian 16-bit grey picture by its range once:
    the answer names that range one time, and the Tone check starts from the
    ramp's own middle grey."""
    src = tmp_path / "scan.tif"
    _big_endian_ramp(src)
    out = tmp_path / "brighter.png"
    text = asyncio.run(images.handle_edit_image({"path": str(src), "output_path": str(out),
                                                 "operations": [{"op": "resize", "width": 12, "height": 8,
                                                                 "maintain_aspect": False},
                                                                {"op": "brightness", "factor": 1.1}]}))
    assert text.count("was read as") == 1
    assert images.RANGE_READ.format(range="0 to 4095 (12 bits)") in text
    before = re.search(r"Tone check \(before → after\): mean (\d+) →", text)
    assert before and 100 <= int(before.group(1)) <= 155, text


def test_a_big_endian_16_bit_grey_overlay_is_pasted_by_its_range(previews, tmp_path, monkeypatch):
    """A big-endian 16-bit grey picture pasted on a photo shows its ramp,
    read by its range, and not white."""
    from PIL import Image

    import shared

    monkeypatch.setattr(shared, "_resolve_path", _ident)
    base = tmp_path / "photo.png"
    Image.new("RGB", (40, 30), (0, 0, 120)).save(base)
    overlay = tmp_path / "scan.tif"
    _big_endian_ramp(overlay)
    out = tmp_path / "with-scan.png"
    text = asyncio.run(images.handle_edit_image({"path": str(base), "output_path": str(out), "operations": [
        {"op": "paste_image", "image_path": str(overlay), "x": 0, "y": 0}]}))
    with Image.open(out) as saved:
        row = np.asarray(saved.convert("L"), dtype=np.int64)[8][:24]
    assert row[0] < 20 and 100 < row[12] < 160 and row[-1] > 235, (row, text)


def _pasted(tmp_path, monkeypatch, base, layer, **at):
    """The picture ``layer`` pasted on ``base`` gives, read back as RGBA."""
    from PIL import Image

    import shared

    monkeypatch.setattr(shared, "_resolve_path", _ident)
    base.save(tmp_path / "base.png")
    layer.save(tmp_path / "layer.png")
    out = tmp_path / "whole.png"
    text = asyncio.run(images.handle_edit_image({"path": str(tmp_path / "base.png"), "output_path": str(out),
                                                 "operations": [{"op": "paste_image",
                                                                 "image_path": str(tmp_path / "layer.png"), **at}]}))
    with Image.open(out) as saved:
        return saved.convert("RGBA"), text


@pytest.mark.parametrize("base_mode", ["RGB", "RGBA"])
def test_a_half_see_through_layer_keeps_a_solid_picture_solid(previews, tmp_path, monkeypatch, base_mode):
    """Layers put back together: a solid picture, one saved with an alpha band
    whose every pixel is solid included, stays solid under a half see-through
    layer, its colours mixed."""
    from PIL import Image

    base = Image.new(base_mode, (8, 8), (200, 0, 0) if base_mode == "RGB" else (200, 0, 0, 255))
    whole, text = _pasted(tmp_path, monkeypatch, base, Image.new("RGBA", (8, 8), (0, 0, 200, 128)))
    red, _green, blue, alpha = whole.getpixel((4, 4))
    assert alpha == 255 and 90 <= red <= 110 and 90 <= blue <= 110, text


def test_a_see_through_picture_keeps_what_no_layer_covers(previews, tmp_path, monkeypatch):
    """Off the picture's edge too: the part of a layer past it is left out."""
    from PIL import Image

    base = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    whole, text = _pasted(tmp_path, monkeypatch, base, Image.new("RGBA", (8, 8), (0, 0, 200, 255)), x=-4)
    assert whole.getpixel((1, 4)) == (0, 0, 200, 255) and whole.getpixel((6, 4))[3] == 0, text


def test_a_palette_layer_with_a_see_through_colour_pastes_it_see_through(previews, tmp_path, monkeypatch):
    from PIL import Image

    layer = Image.new("P", (8, 8), 0)
    layer.putpalette([0, 0, 0, 0, 0, 200] + [0] * 762)
    layer.paste(1, (4, 0, 8, 8))
    layer.info["transparency"] = 0
    whole, text = _pasted(tmp_path, monkeypatch, Image.new("RGB", (8, 8), (200, 0, 0)), layer)
    assert whole.getpixel((1, 4)) == (200, 0, 0, 255) and whole.getpixel((6, 4)) == (0, 0, 200, 255), text
