"""What a stand-in for the Recover bin's door was handed (bytes, a descriptor
or a staged copy), as bytes. A descriptor is read by offset, so the door reads
it whole after."""

import os
from pathlib import Path


def bytes_of(source: "bytes | int | Path") -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, Path):
        return source.read_bytes()
    out, offset = bytearray(), 0
    while chunk := os.pread(source, 1 << 20, offset):
        out += chunk
        offset += len(chunk)
    return bytes(out)
