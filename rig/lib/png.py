"""A PNG made and read with the standard library alone: the rig runs on the
machine's own Python, which has no picture library.

``make`` writes a picture from rows of RGB pixels. ``read`` reads one back
into its size and the opacity of each pixel, for the 8-bit pictures a tool
saves; any other kind is refused with what it is.
"""
from __future__ import annotations

import struct
import zlib

SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Colour type -> samples per pixel, at 8 bits a sample.
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


class NotAPicture(ValueError):
    """The bytes are no PNG this reader takes."""


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def make(rows: list[list[tuple[int, int, int]]]) -> bytes:
    """An RGB picture of ``rows`` (each a list of (r, g, b)), 8 bits a sample."""
    height, width = len(rows), len(rows[0])
    raw = b"".join(b"\x00" + bytes(v for pixel in row for v in pixel) for row in rows)
    return (SIGNATURE + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b""))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _unfilter(data: bytes, width: int, height: int, bpp: int) -> list[bytes]:
    stride = width * bpp
    rows, prior, at = [], bytes(stride), 0
    for _ in range(height):
        kind, line = data[at], bytearray(data[at + 1:at + 1 + stride])
        at += 1 + stride
        if kind > 4:
            raise NotAPicture(f"a row filter {kind}, which PNG does not have")
        for i in range(stride if kind else 0):
            left = line[i - bpp] if i >= bpp else 0
            up = prior[i]
            corner = prior[i - bpp] if i >= bpp else 0
            guess = (0, left, up, (left + up) // 2, _paeth(left, up, corner) if kind == 4 else 0)[kind]
            line[i] = (line[i] + guess) & 0xFF
        rows.append(bytes(line))
        prior = bytes(line)
    return rows


def read(data: bytes) -> tuple[int, int, list[list[int]]]:
    """(width, height, the opacity of each pixel row by row, 0 to 255). A picture
    with no opacity of its own reads 255 everywhere."""
    if not data.startswith(SIGNATURE):
        raise NotAPicture(f"not a PNG: it opens {data[:8]!r}")
    at, header, idat, trns = len(SIGNATURE), None, b"", b""
    while at < len(data):
        (size,), kind = struct.unpack(">I", data[at:at + 4]), data[at + 4:at + 8]
        body = data[at + 8:at + 8 + size]
        at += 12 + size
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IEND":
            break
    if header is None:
        raise NotAPicture("a PNG with no header")
    width, height, depth, colour, _, _, interlace = header
    if depth != 8 or colour not in CHANNELS or interlace:
        raise NotAPicture(f"a PNG this reader does not take: {depth} bits, colour type {colour}, interlace {interlace}")
    rows = _unfilter(zlib.decompress(idat), width, height, CHANNELS[colour])
    if colour == 6:
        return width, height, [list(row[3::4]) for row in rows]
    if colour == 4:
        return width, height, [list(row[1::2]) for row in rows]
    if colour == 3:
        return width, height, [[trns[i] if i < len(trns) else 255 for i in row] for row in rows]
    return width, height, [[255] * width for _ in rows]
