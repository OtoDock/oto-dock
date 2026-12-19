"""edit_image's tone and colour operations: highlights and shadows as a
local tone curve on luminance, the black and white points, clarity,
dark-channel-prior dehaze (He et al. 2011) with a bound, sigmoid split toning
(darktable's colorbalancergb), cosine-bell per-colour HSL, chroma-only
denoise (YCbCr). Each takes the edit job, the operation's context and its
keys, and replaces ``job.img``.

Every operation here gets the picture in its working mode (``images.working``:
RGB, or RGBA with transparency) and keeps the alpha apart: an alpha is never
a tone (``split_alpha``, ``with_alpha``).
"""

from __future__ import annotations

import contextlib
from typing import Any

from formats.pdf.pages import whole
from results import OpCtx


def split_alpha(img: Any) -> tuple[Any, Any]:
    """``(rgb, alpha)``: the colour planes as floats in 0..1 (height x width x
    3) and the alpha plane as it is, None for a picture with none."""
    import numpy as np

    arr = np.asarray(img, dtype=np.float32) / 255.0
    if arr.ndim == 2:
        return np.repeat(arr[:, :, None], 3, axis=2), None
    if arr.shape[2] == 4:
        return np.ascontiguousarray(arr[:, :, :3]), np.asarray(img)[:, :, 3].copy()
    return arr[:, :, :3], None


def with_alpha(rgb: Any, alpha: Any) -> Any:
    """The picture again from ``split_alpha``'s planes, its alpha untouched."""
    import numpy as np
    from PIL import Image

    out = np.clip(np.rint(rgb * 255), 0, 255).astype(np.uint8)
    if alpha is None:
        return Image.fromarray(out, "RGB")
    return Image.fromarray(np.dstack([out, alpha]), "RGBA")


def _luminance(rgb: Any) -> Any:
    return 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]


def _blur(plane: Any, alpha: Any = None) -> Any:
    """``plane`` blurred over 1.5 % of the short side (2 px at least). A
    transparent pixel weighs nothing, so a cut-out's hidden pixels never
    reach the edge of what shows."""
    import numpy as np
    from PIL import Image, ImageFilter

    radius = max(2.0, min(plane.shape) * 0.015)

    def gaussian(values: Any) -> Any:
        image = Image.fromarray(np.clip(np.rint(values * 255), 0, 255).astype(np.uint8), "L")
        return np.asarray(image.filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32) / 255.0

    if alpha is None:
        return gaussian(plane)
    weight = alpha.astype(np.float32) / 255.0
    spread = gaussian(weight)
    return np.where(spread > 1e-3, gaussian(plane * weight) / np.maximum(spread, 1e-3), plane)


def _local_base(lum: Any, alpha: Any = None) -> Any:
    """Half the luminance and half its blur: a tone moved by this base keeps
    a picture's edges, where the blur alone would draw halos and the
    luminance alone would flatten detail."""
    return 0.5 * lum + 0.5 * _blur(lum, alpha)


def _room(rgb: Any, lum: Any, alpha: Any) -> Any:
    """The largest lift each place takes before its neighbourhood's
    strongest channel passes ``_ROOM``, judged on the blurred planes. The
    whole neighbourhood gets the same bound, so a saturated colour keeps its
    texture where a bound per pixel would flatten it."""
    import numpy as np

    peak = np.maximum(_blur(np.max(rgb, axis=2), alpha), 1e-3)
    return (_blur(lum, alpha) + 0.02) * np.maximum(_ROOM / peak - 1.0, 0.0)


# A shadow lift stops where a neighbourhood's strongest channel would pass
# _ROOM. A pixel of that neighbourhood still above it eases toward white past
# _SHOULDER and never reaches it.
_ROOM = 0.9
_SHOULDER = 0.95


def _move_luminance(rgb: Any, lum: Any, delta: Any) -> Any:
    """``rgb`` with its luminance moved by ``delta``: each pixel's colour
    scaled by ``(Y' + 0.02) / (Y + 0.02)``, a ratio that keeps a colour's hue
    and saturation. The 0.02 damps the ratio near black, so noise there grows
    less than with a plain ratio, though it still grows with the lift. A lift
    that would take a channel past ``_SHOULDER`` is eased toward white: the
    channel keeps its order and texture and never reaches 1."""
    import numpy as np

    target = np.clip(lum + delta, 0.0, 1.0)
    gain = (target + 0.02) / (lum + 0.02)
    peak = np.max(rgb, axis=2)
    lifted = peak * gain
    start = np.maximum(peak, _SHOULDER)
    over = np.maximum(lifted - start, 0.0) / np.maximum(1.0 - start, 1e-6)
    eased = np.where(lifted > start, start + (1.0 - start) * over / (1.0 + over), lifted)
    gain = np.where(peak > 1e-6, eased / np.maximum(peak, 1e-6), gain)
    return np.clip(rgb * gain[:, :, None], 0.0, 1.0)


# The curves' peaks, measured on a grey ramp and three real photos: shadows
# +100 lifts a level of 32 to about 70, highlights -100 takes 224 to about
# 184, and white, black and middle grey stay where they are.
_SHADOWS_LIFT = 0.20
_SHADOWS_DEEPEN = 0.13
_HIGHLIGHTS_RECOVER = 0.167
_HIGHLIGHTS_LIFT = 0.08


def op_highlights(job: Any, ctx: OpCtx, op: dict) -> None:
    """The bright tones: a bump ``u**2 * (1 - u)`` on the local base, zero at
    middle grey and at white, its peak at 0.83 of the range, down for a
    negative amount (recovery), up for a positive one, never past white. Its
    slope stays bounded at white, so a smooth sky into a clipped sun keeps
    its gradient."""
    import numpy as np

    amount = max(-100.0, min(100.0, float(op.get("amount", 0))))
    if amount == 0:
        return
    rgb, alpha = split_alpha(job.img)
    lum = _luminance(rgb)
    u = np.clip((_local_base(lum, alpha) - 0.5) / 0.5, 0.0, 1.0)
    bump = u * u * (1.0 - u) / 0.148
    s = amount / 100.0
    delta = s * (_HIGHLIGHTS_RECOVER if s < 0 else _HIGHLIGHTS_LIFT) * bump
    if s > 0:
        delta = np.minimum(delta, 0.9 * (1.0 - lum))
    job.img = with_alpha(_move_luminance(rgb, lum, delta), alpha)


def op_shadows(job: Any, ctx: OpCtx, op: dict) -> None:
    """The dark tones: a bump on the local base that peaks at 0.2 and is
    zero at black and from 0.6 up, up for a positive amount (opening the
    shadows), down for a negative one, never below black. A lift is bounded
    by ``_room``, so a dark saturated colour opens as far as its strongest
    channel allows and keeps its texture."""
    import numpy as np

    amount = max(-100.0, min(100.0, float(op.get("amount", 0))))
    if amount == 0:
        return
    rgb, alpha = split_alpha(job.img)
    lum = _luminance(rgb)
    u = np.clip(_local_base(lum, alpha) / 0.6, 0.0, 1.0)
    bump = u * (1.0 - u) ** 2 / 0.148
    s = amount / 100.0
    delta = s * (_SHADOWS_LIFT if s > 0 else _SHADOWS_DEEPEN) * bump
    if s > 0:
        delta = np.minimum(delta, _room(rgb, lum, alpha))
    else:
        delta = np.maximum(delta, -0.7 * lum)
    job.img = with_alpha(_move_luminance(rgb, lum, delta), alpha)


def op_blacks(job: Any, ctx: OpCtx, op: dict) -> None:
    level = float(op.get("level", 0))
    if level == 0:
        return
    rgb, alpha = split_alpha(job.img)
    if level > 0:
        lift = level / 100.0 * 0.08
        rgb = lift + rgb * (1.0 - lift)
    else:
        rgb = rgb ** (1.0 + abs(level) / 100.0 * 0.5)
    job.img = with_alpha(rgb, alpha)


def op_whites(job: Any, ctx: OpCtx, op: dict) -> None:
    """The white point. Positive lifts the bright tones toward white and
    clips the top first, negative brings the brightest down; a gain that
    grows from the mid tones to white, so the shadows stay and no tone
    passes another (level 100 moves the white point by a fifth)."""
    import numpy as np

    level = max(-100.0, min(100.0, float(op.get("level", 0))))
    if level == 0:
        return
    rgb, alpha = split_alpha(job.img)
    t = np.clip((rgb - 0.35) / 0.65, 0, 1)
    weight = t * t * (3 - 2 * t)
    point = 1.0 - abs(level) / 100.0 * 0.2
    if level > 0:
        rgb = rgb * (1 + (1 / point - 1) * weight)
    else:
        rgb = rgb * (1 - (1 - point) * weight)
    job.img = with_alpha(rgb, alpha)


def op_clarity(job: Any, ctx: OpCtx, op: dict) -> None:
    import numpy as np
    from PIL import Image, ImageFilter

    amount = float(op.get("amount", 20))
    rgb, alpha = split_alpha(job.img)
    radius = max(3, int(job.img.width * 0.02))
    scale = amount / 100.0 * 0.4
    lum = (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]) * 255.0
    lum_img = Image.fromarray(lum.astype(np.uint8), "L")
    lum_blur = np.asarray(lum_img.filter(ImageFilter.GaussianBlur(radius=radius)), dtype=np.float32)
    detail = lum - lum_blur
    midtone_w = np.exp(-((lum / 255.0 - 0.5) ** 2) / (2 * 0.2**2))
    lum_boost = detail * scale * midtone_w
    ratio = ((lum + lum_boost) / np.maximum(lum, 1.0))[:, :, np.newaxis]
    job.img = with_alpha(rgb * ratio, alpha)


# The share of the estimated haze the strongest dehaze removes, and the least
# transmission it trusts: the dark-channel prior reads every grey as haze, and
# unbounded at full strength it turns most of a grey ramp black.
_DEHAZE_SHARE = 0.65
_DEHAZE_MIN_TRANSMISSION = 0.35


def op_dehaze(job: Any, ctx: OpCtx, op: dict) -> None:
    import numpy as np
    from scipy.ndimage import minimum_filter, uniform_filter

    strength = max(0.0, min(1.0, float(op.get("strength", 0.3))))
    if strength == 0:
        return
    rgb, alpha = split_alpha(job.img)
    dark = np.min(rgb, axis=2)
    win = max(5, int(min(job.img.width, job.img.height) * 0.01))
    dark_channel = dark
    with contextlib.suppress(Exception):  # scipy's filter on an odd window raises anything, the raw channel stands
        dark_channel = minimum_filter(dark, size=win)
    n_pixels = max(1, int(dark_channel.size * 0.001))
    threshold = np.partition(dark_channel.ravel(), -n_pixels)[-n_pixels]
    bright_mask = dark_channel >= threshold
    air = np.clip(np.array([rgb[:, :, c][bright_mask].mean() for c in range(3)]), 0.5, 1.0)
    transmission = 1.0 - _DEHAZE_SHARE * strength * np.min(rgb / air[None, None, :], axis=2)
    transmission = np.clip(transmission, 0.1, 1.0)
    with contextlib.suppress(Exception):
        transmission = uniform_filter(transmission, size=win * 4)
    transmission = np.maximum(transmission, _DEHAZE_MIN_TRANSMISSION)[:, :, None]
    job.img = with_alpha((rgb - air[None, None, :]) / transmission + air[None, None, :], alpha)


def op_split_tone(job: Any, ctx: OpCtx, op: dict) -> None:
    import colorsys

    import numpy as np

    arr, alpha = split_alpha(job.img)
    lum = (
        0.299 * arr[:, :, 0]
        + 0.587 * arr[:, :, 1]
        + 0.114 * arr[:, :, 2]
    )
    fulcrum = 0.1845
    x_offset = lum - fulcrum
    x_norm = x_offset / (fulcrum + 1e-7)
    weight = 4.0
    with np.errstate(over="ignore"):
        shadow_mask = 1.0 / (
            1.0
            + np.exp(np.clip(x_norm * weight, -20, 20))
        )
        highlight_mask = 1.0 / (
            1.0
            + np.exp(np.clip(-x_norm * weight, -20, 20))
        )
    s_comp = 1.0 - shadow_mask
    h_comp = 1.0 - highlight_mask
    midtone_mask = (
        np.exp(-(x_offset**2) * weight / 4.0)
        * s_comp**2
        * h_comp**2
        * 8.0
    )

    for zone_name, mask in [
        ("shadows", shadow_mask),
        ("midtones", midtone_mask),
        ("highlights", highlight_mask),
    ]:
        zone = op.get(zone_name)
        if not zone:
            continue
        hue = float(zone.get("hue", 0)) / 360.0
        sat = float(zone.get("saturation", 50)) / 100.0
        strength_z = float(zone.get("strength", 0.15))
        tr, tg, tb = colorsys.hls_to_rgb(hue, 0.5, sat)
        tint = (
            np.array([tr, tg, tb], dtype=np.float32) - 0.5
        )
        zone_mask = mask[:, :, np.newaxis] * strength_z
        arr = arr + tint[np.newaxis, np.newaxis, :] * zone_mask

    job.img = with_alpha(arr, alpha)


def op_hsl_adjust(job: Any, ctx: OpCtx, op: dict) -> None:
    import numpy as np

    arr, alpha = split_alpha(job.img)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin
    light = (cmax + cmin) / 2
    sat = np.where(
        delta < 1e-7,
        0,
        delta / (1 - np.abs(2 * light - 1) + 1e-7),
    )
    hue = np.zeros_like(delta)
    mask_r = (cmax == r) & (delta > 1e-7)
    mask_g = (cmax == g) & (delta > 1e-7)
    mask_b = (cmax == b) & (delta > 1e-7)
    hue[mask_r] = (
        60
        * (
            (g[mask_r] - b[mask_r])
            / (delta[mask_r] + 1e-7)
        )
    ) % 360
    hue[mask_g] = (
        60
        * (
            (b[mask_g] - r[mask_g])
            / (delta[mask_g] + 1e-7)
        )
        + 120
    )
    hue[mask_b] = (
        60
        * (
            (r[mask_b] - g[mask_b])
            / (delta[mask_b] + 1e-7)
        )
        + 240
    )
    hue = hue % 360

    color_ranges = {
        "red": (0, 45),
        "orange": (30, 40),
        "yellow": (60, 40),
        "green": (120, 50),
        "aqua": (180, 45),
        "blue": (240, 45),
        "purple": (270, 35),
        "magenta": (330, 40),
    }
    sat_gate = np.clip(sat * 5, 0, 1)

    for color_name, (center, width) in color_ranges.items():
        adj = op.get(color_name)
        if not adj:
            continue
        h_shift = float(adj.get("hue", 0))
        s_shift = float(adj.get("saturation", 0)) / 100.0
        l_shift = float(adj.get("lightness", 0)) / 100.0
        diff = np.minimum(
            np.abs(hue - center),
            360 - np.abs(hue - center),
        )
        w = (
            np.where(
                diff < width,
                0.5 * (1 + np.cos(np.pi * diff / width)),
                0.0,
            )
            * sat_gate
        )
        if h_shift:
            hue = hue + h_shift * w
            hue = hue % 360
        if s_shift:
            sat = sat + s_shift * 0.5 * w
            sat = np.clip(sat, 0, 1)
        if l_shift:
            light = light + l_shift * 0.3 * w
            light = np.clip(light, 0, 1)

    c = (1 - np.abs(2 * light - 1)) * sat
    x = c * (1 - np.abs((hue / 60) % 2 - 1))
    m = light - c / 2
    h_sector = (hue / 60).astype(int) % 6
    r_out = np.where(
        h_sector == 0, c,
        np.where(h_sector == 1, x,
        np.where(h_sector == 4, x,
        np.where(h_sector == 5, c, 0))),
    )
    g_out = np.where(
        h_sector == 0, x,
        np.where(h_sector == 1, c,
        np.where(h_sector == 2, c,
        np.where(h_sector == 3, x, 0))),
    )
    b_out = np.where(
        h_sector == 2, x,
        np.where(h_sector == 3, c,
        np.where(h_sector == 4, c,
        np.where(h_sector == 5, x, 0))),
    )
    arr_out = np.stack(
        [(r_out + m), (g_out + m), (b_out + m)], axis=2
    )
    job.img = with_alpha(arr_out, alpha)


def op_denoise(job: Any, ctx: OpCtx, op: dict) -> None:
    from PIL import Image, ImageFilter

    strength = whole(ctx, op.get("strength", 3), "strength")
    alpha = job.img.getchannel("A") if "A" in job.img.getbands() else None
    ycbcr = job.img.convert("YCbCr")
    y, cb, cr = ycbcr.split()
    radius = max(1, strength * 0.8)
    cb = cb.filter(ImageFilter.GaussianBlur(radius=radius))
    cr = cr.filter(ImageFilter.GaussianBlur(radius=radius))
    if strength >= 4:
        y = y.filter(ImageFilter.GaussianBlur(radius=0.3))
    ycbcr_out = Image.merge("YCbCr", (y, cb, cr))
    job.img = ycbcr_out.convert("RGB")
    if alpha is not None:
        job.img.putalpha(alpha)


# ---------------------------------------------------------------------------
# Edit — background removal, blur region, compress, convert
# ---------------------------------------------------------------------------
