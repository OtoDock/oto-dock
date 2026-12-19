"""Tone-check feedback loop: edit_image results carry numeric before→after
luminance stats for tonal ops, and the exposure direction is what the docs
promise (gamma > 1 brightens)."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import images

pytestmark = pytest.mark.image


async def _async_ident(p, writing=False, **kw):
    return p


def _run(coro):
    return asyncio.run(coro)


def _gradient(tmp_path, name="grad.png"):
    """Horizontal 0→255 gradient — every tone zone represented."""
    from PIL import Image

    img = Image.new("RGB", (256, 64))
    px = img.load()
    for x in range(256):
        for y in range(64):
            px[x, y] = (x, x, x)
    p = tmp_path / name
    img.save(p)
    return str(p)


def _mean_luma(path):
    import numpy as np
    from PIL import Image

    arr = np.asarray(Image.open(path).convert("L"), dtype=float)
    return arr.mean()


def test_tone_check_line_present_for_tonal_ops(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    out = str(tmp_path / "out.png")
    result = _run(images.handle_edit_image({
        "path": src, "output_path": out,
        "operations": [{"type": "exposure", "gamma": 1.3}],
    }))
    assert "Tone check (before → after)" in result
    assert "mean" in result and "clipped blacks" in result


def test_no_tone_check_for_geometry_only(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    out = str(tmp_path / "out.png")
    result = _run(images.handle_edit_image({
        "path": src, "output_path": out,
        "operations": [{"type": "crop", "left": 0, "top": 0,
                        "right": 128, "bottom": 64}],
    }))
    assert "Tone check" not in result


def test_exposure_gamma_direction_matches_docs(tmp_path, monkeypatch):
    """gamma > 1 BRIGHTENS, < 1 DARKENS — the documented contract."""
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    before = _mean_luma(src)

    brighter = str(tmp_path / "bright.png")
    _run(images.handle_edit_image({
        "path": src, "output_path": brighter,
        "operations": [{"type": "exposure", "gamma": 1.3}],
    }))
    assert _mean_luma(brighter) > before + 5

    darker = str(tmp_path / "dark.png")
    _run(images.handle_edit_image({
        "path": src, "output_path": darker,
        "operations": [{"type": "exposure", "gamma": 0.75}],
    }))
    assert _mean_luma(darker) < before - 5


def test_color_temperature_direction_matches_docs(tmp_path, monkeypatch):
    """>5500 warms (red up, blue down) per the skill."""
    import numpy as np
    from PIL import Image

    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = tmp_path / "gray.png"
    Image.new("RGB", (64, 64), (128, 128, 128)).save(src)
    out = str(tmp_path / "warm.png")
    _run(images.handle_edit_image({
        "path": str(src), "output_path": out,
        "operations": [{"type": "color_temperature", "temperature": 8000}],
    }))
    arr = np.asarray(Image.open(out), dtype=float)
    assert arr[..., 0].mean() > arr[..., 2].mean()  # warmer: R > B
    assert "above 5500 is warmer, below cooler" in images.CATALOG.help("color_temperature")


def test_tone_stats_values_sane():
    from PIL import Image

    black = Image.new("RGB", (32, 32), (0, 0, 0))
    stats = images._tone_stats(black)
    assert stats["clip_black"] == 100.0
    assert stats["clip_white"] == 0.0
    white = Image.new("RGB", (32, 32), (255, 255, 255))
    stats = images._tone_stats(white)
    assert stats["clip_white"] == 100.0
    assert stats["highlights"] == 100.0


def test_analyze_image_reports_clipping(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    result = _run(images.handle_analyze_image({"path": src}))
    assert "Clipped: blacks ≤5" in result
    assert "whites ≥250" in result


def test_blacks_level_direction_matches_docs(tmp_path, monkeypatch):
    """blacks level is RELATIVE: negative deepens, positive lifts, 0 no-op."""
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    from PIL import Image

    src = tmp_path / "veiled.png"
    Image.new("RGB", (64, 64), (100, 100, 100)).save(src)
    before = _mean_luma(src)

    deeper = str(tmp_path / "deep.png")
    _run(images.handle_edit_image({
        "path": str(src), "output_path": deeper,
        "operations": [{"type": "blacks", "level": -40}],
    }))
    assert _mean_luma(deeper) < before - 5

    lifted = str(tmp_path / "lift.png")
    _run(images.handle_edit_image({
        "path": str(src), "output_path": lifted,
        "operations": [{"type": "blacks", "level": 20}],
    }))
    assert _mean_luma(lifted) > before + 1

    noop = str(tmp_path / "noop.png")
    _run(images.handle_edit_image({
        "path": str(src), "output_path": noop,
        "operations": [{"type": "blacks", "level": 0}],
    }))
    assert abs(_mean_luma(noop) - before) < 1


def test_dehaze_runs_and_lowers_mean(tmp_path, monkeypatch):
    """dehaze imports scipy (a container dep — this guards the requirement)
    and darkens a veiled image, per the documented side effect."""
    pytest.importorskip("scipy")
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    import numpy as np
    from PIL import Image

    # A scene under a light grey veil: its contrast squeezed, its mean lifted.
    ramp = np.tile(np.linspace(20, 235, 64), (64, 1))
    scene = np.stack([ramp, ramp[::-1], ramp.T], axis=2)
    src = tmp_path / "hazy.png"
    Image.fromarray((scene * 0.55 + 0.45 * 215).astype(np.uint8), "RGB").save(src)
    out = str(tmp_path / "dehazed.png")
    result = _run(images.handle_edit_image({
        "path": str(src), "output_path": out,
        "operations": [{"type": "dehaze", "strength": 0.3}],
    }))
    assert "Error" not in result
    assert "Tone check" in result
    assert _mean_luma(out) < _mean_luma(src)
    spread = [np.asarray(Image.open(p).convert("L"), dtype=float).std() for p in (src, out)]
    assert spread[1] > spread[0]


def test_analyze_flags_hard_clipping(tmp_path, monkeypatch):
    """>3% pixels at the rails → explicit unrecoverable-detail suggestions."""
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    from PIL import Image

    blown = tmp_path / "blown.png"
    img = Image.new("RGB", (100, 100), (128, 128, 128))
    img.paste((255, 255, 255), (0, 0, 100, 30))
    img.save(blown)
    result = _run(images.handle_analyze_image({"path": str(blown)}))
    assert "Blown highlights" in result

    crushed = tmp_path / "crushed.png"
    img = Image.new("RGB", (100, 100), (128, 128, 128))
    img.paste((0, 0, 0), (0, 0, 100, 30))
    img.save(crushed)
    result = _run(images.handle_analyze_image({"path": str(crushed)}))
    assert "Crushed blacks" in result


def test_unparseable_operations_error_not_silent_copy(tmp_path, monkeypatch):
    """A non-empty operations arg that normalizes to nothing must FAIL, not
    save an unchanged copy that reads as success."""
    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    out = str(tmp_path / "out.png")
    result = _run(images.handle_edit_image({
        "path": src, "output_path": out,
        "operations": ["grayscale", "sharpen"],  # bare strings — unusable
    }))
    assert result.startswith("Nothing saved:")
    assert "2 of 2 operations are not valid, so none ran" in result
    assert not Path(out).exists()


def _ramp_row(tmp_path, monkeypatch, level, name):
    """The 0 to 255 ramp after ``whites`` at ``level``: one value per input level."""
    import numpy as np
    from PIL import Image

    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = _gradient(tmp_path)
    out = str(tmp_path / name)
    _run(images.handle_edit_image({
        "path": src, "output_path": out,
        "operations": [{"type": "whites", "level": level}],
    }))
    return np.asarray(Image.open(out).convert("L"), dtype=int)[0]


def test_whites_moves_the_white_point_and_leaves_the_shadows(tmp_path, monkeypatch):
    """whites is RELATIVE: positive lifts the bright tones toward white,
    negative brings them down, the shadows stay, 0 is no change."""
    import numpy as np

    up = _ramp_row(tmp_path, monkeypatch, 50, "up.png")
    down = _ramp_row(tmp_path, monkeypatch, -50, "down.png")
    same = _ramp_row(tmp_path, monkeypatch, 0, "same.png")
    assert list(same) == list(range(256))
    assert up[224] >= 236 and up[192] >= 202          # the bright tones lift
    assert up[255] == 255 and up[64] <= 65            # the top stays white, the shadows stay
    assert down[255] <= 235 and down[224] <= 210      # the brightest come down
    assert down[64] >= 63
    for level in (100, -100, 20, -20):
        row = _ramp_row(tmp_path, monkeypatch, level, f"r{level}.png")
        assert (np.diff(row) >= 0).all(), level       # no tone passes another


def test_whites_keeps_a_pictures_transparency(tmp_path, monkeypatch):
    import numpy as np
    from PIL import Image

    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = tmp_path / "logo.png"
    Image.new("RGBA", (16, 16), (230, 230, 230, 255)).save(src)
    out = str(tmp_path / "logo-out.png")
    _run(images.handle_edit_image({
        "path": str(src), "output_path": out,
        "operations": [{"type": "whites", "level": -60}],
    }))
    arr = np.asarray(Image.open(out))
    assert arr.shape[2] == 4 and (arr[..., 3] == 255).all()
    assert arr[..., 0].max() < 215


def test_whites_keeps_a_grey_pictures_transparency(tmp_path, monkeypatch):
    """The alpha channel is no tone: a grey picture with transparency keeps
    it through whites, and stays grey."""
    import numpy as np
    from PIL import Image

    monkeypatch.setattr(images, "_resolve_path", _async_ident)
    src = tmp_path / "grey.png"
    Image.new("LA", (16, 16), (230, 200)).save(src)
    out = str(tmp_path / "grey-out.png")
    _run(images.handle_edit_image({"path": str(src), "output_path": out,
                                   "operations": [{"type": "whites", "level": -60}]}))
    saved = Image.open(out)
    arr = np.asarray(saved)
    assert saved.mode == "LA" and (arr[..., 1] == 200).all()
    assert arr[..., 0].max() < 215


def _ramp_after(op: dict) -> list[int]:
    import numpy as np
    from PIL import Image

    from formats.pdf import image_tone

    job = type("Job", (), {})()
    job.img = Image.fromarray(np.stack([np.tile(np.arange(256, dtype=np.uint8), (64, 1))] * 3, axis=2), "RGB")
    getattr(image_tone, "op_" + op["type"])(job, None, op)
    return [int(v) for v in np.asarray(job.img.convert("L"))[0]]


@pytest.mark.parametrize(("op", "level", "lo", "hi"), [
    # shadows open the dark tones as a photo editor's do, and leave the bright ones
    ({"type": "shadows", "amount": 50}, 32, 48, 54),
    ({"type": "shadows", "amount": 100}, 32, 67, 75),
    ({"type": "shadows", "amount": 100}, 64, 104, 114),
    ({"type": "shadows", "amount": 100}, 192, 191, 193),
    ({"type": "shadows", "amount": -100}, 64, 30, 40),
    # highlights bring the bright tones down, leave mid grey and white
    ({"type": "highlights", "amount": -50}, 224, 201, 207),
    ({"type": "highlights", "amount": -100}, 224, 181, 189),
    ({"type": "highlights", "amount": -100}, 128, 120, 128),
    ({"type": "highlights", "amount": -100}, 255, 254, 255),
    ({"type": "highlights", "amount": 100}, 192, 200, 214),
])
def test_shadows_and_highlights_move_a_ramp_as_far_as_a_photo_editor(op, level, lo, hi):
    assert lo <= _ramp_after(op)[level] <= hi


@pytest.mark.parametrize("op", [{"type": t, "amount": a} for t in ("shadows", "highlights")
                                for a in (-100, -50, 50, 100)])
def test_no_tone_passes_another(op):
    import numpy as np

    assert (np.diff(_ramp_after(op)) >= 0).all()


def test_dehaze_at_full_strength_keeps_a_grey_ramp(tmp_path):
    row = _ramp_after({"type": "dehaze", "strength": 1.0})
    assert sum(v <= 5 for v in row) / len(row) < 0.08     # unbounded, most of the ramp goes black
    assert 70 < sum(row) / len(row) < 100                 # it still takes the veil off


def test_the_photo_guide_says_what_the_curves_do():
    """The guide's measured numbers are the curves' own: a change of a curve
    changes the guide with it."""
    import re

    guide = (Path(__file__).parent.parent / "skills" / "photo-editing-guide" / "SKILL.md").read_text()
    text = " ".join(guide.split())
    lift = re.search(r"\+50 lifts a level of 32 to (\d+), \+100 to (\d+)", text)
    down = re.search(r"-50 takes 224 to (\d+), -100 takes it to (\d+)", text)
    assert lift and down
    for (op, level), said in zip((({"type": "shadows", "amount": 50}, 32), ({"type": "shadows", "amount": 100}, 32),
                                  ({"type": "highlights", "amount": -50}, 224),
                                  ({"type": "highlights", "amount": -100}, 224)),
                                 (*lift.groups(), *down.groups()), strict=True):
        assert abs(_ramp_after(op)[level] - int(said)) <= 2, (op, said)


def _after(img, op: dict):
    from formats.pdf import image_tone

    job = type("Job", (), {})()
    job.img = img.copy()
    getattr(image_tone, "op_" + op["type"])(job, None, op)
    return job.img


@pytest.mark.parametrize("channel", [0, 2])
@pytest.mark.parametrize("amount", [30, 60, 100])
def test_shadows_keep_a_strong_colours_texture(channel, amount):
    """A textured dark red or blue opens without its strongest channel
    pinned at 255, and keeps its texture."""
    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(1)
    plane = np.zeros((96, 96, 3))
    plane[..., channel] = 170 + rng.normal(0, 18, (96, 96))
    plane[..., 1] = 20 + rng.normal(0, 4, (96, 96))
    plane[..., 2 - channel] = 25
    img = Image.fromarray(np.clip(plane, 0, 255).astype(np.uint8), "RGB")
    before = np.asarray(img)[..., channel].astype(float)
    after = np.asarray(_after(img, {"type": "shadows", "amount": amount}))[..., channel].astype(float)
    assert (after >= 255).mean() == 0
    assert after.std() >= 0.8 * before.std()
    assert after.mean() > before.mean() + 20


@pytest.mark.parametrize("amount", [-100, -50, 50, 100])
def test_highlights_keep_a_smooth_gradient_into_white(amount):
    """Neighbouring levels near white stay neighbours: no contour beside a
    clipped sun."""
    import numpy as np

    row = _ramp_after({"type": "highlights", "amount": amount})
    assert np.abs(np.diff(row[200:])).max() <= 3


@pytest.mark.parametrize("op", [{"type": "highlights", "amount": -60}, {"type": "shadows", "amount": 60},
                                {"type": "shadows", "amount": -60}])
def test_a_cutouts_hidden_pixels_draw_no_rim(op):
    """A flat grey subject on hidden black comes out flat: the hidden black
    never reaches the local curve along its edge."""
    import numpy as np
    from PIL import Image

    level = 200 if op["type"] == "highlights" else 60
    arr = np.zeros((120, 120, 4), np.uint8)
    arr[30:90, 30:90] = (level, level, level, 255)
    out = np.asarray(_after(Image.fromarray(arr, "RGBA"), op)).astype(int)
    inside = out[30:90, 30:90, 0]
    assert inside.max() - inside.min() <= 2
    assert (out[..., 3] == arr[..., 3]).all()


def test_the_guides_limits_hold():
    """The guide's "Never exceed" line is one set of limits: no range the
    guide gives for an operation passes it, and at the limit a grey ramp
    keeps its order and gains little clipping."""
    import re

    import numpy as np

    guide = (Path(__file__).parent.parent / "skills" / "photo-editing-guide" / "SKILL.md").read_text()
    text = " ".join(guide.split())
    line = re.search(r"Never exceed: (.*?)\.", text).group(1)
    limits = {name: float(v) for name, v in re.findall(r"(highlights|shadows|clarity) [+±]?(\d+)", line)}
    assert set(limits) == {"highlights", "shadows", "clarity"}
    for name in ("shadows", "clarity"):
        bullet = re.search(rf"`{name}` — (.*?)(?= - `|$)", text).group(1)
        said = [float(v) for v in re.findall(r"(?:amount|\+)\s?(\d+)", bullet.split("Measured")[0])]
        assert said and max(said) <= limits[name], (name, said)
    positive = re.search(r"`highlights` — .*?keep it to \+(\d+)", text)
    assert positive and float(positive.group(1)) <= limits["highlights"]
    for op in ({"type": "shadows", "amount": limits["shadows"]}, {"type": "shadows", "amount": -limits["shadows"]},
               {"type": "highlights", "amount": limits["highlights"]}):
        row = np.array(_ramp_after(op))
        assert (np.diff(row) >= 0).all(), op
        assert (row >= 250).mean() <= 0.05 and (row <= 5).mean() <= 0.05, op


@pytest.mark.parametrize(("past", "limit"), [
    ({"type": "shadows", "amount": 150}, {"type": "shadows", "amount": 100}),
    ({"type": "shadows", "amount": -150}, {"type": "shadows", "amount": -100}),
    ({"type": "highlights", "amount": -250}, {"type": "highlights", "amount": -100}),
    ({"type": "dehaze", "strength": 2.0}, {"type": "dehaze", "strength": 1.0}),
])
def test_an_amount_past_the_limit_acts_as_the_limit(past, limit):
    assert _ramp_after(past) == _ramp_after(limit)
