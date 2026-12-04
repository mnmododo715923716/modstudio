"""Minimal PNG header reader (no image decoding)."""
from __future__ import annotations

import struct
from dataclasses import dataclass

PNG_SIG = b"\x89PNG\r\n\x1a\n"
COLOR_TYPES = {0: "gray", 2: "rgb", 3: "palette", 4: "gray_alpha", 6: "rgba"}


@dataclass
class PngInfo:
    width: int
    height: int
    bit_depth: int
    color_type: str
    has_alpha: bool


def read_png_info(data: bytes) -> PngInfo:
    if len(data) < 33 or not data.startswith(PNG_SIG):
        raise ValueError("not a PNG file")
    length, ctype = struct.unpack(">I4s", data[8:16])
    if ctype != b"IHDR" or length != 13:
        raise ValueError("PNG missing IHDR")
    width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
    if color_type not in COLOR_TYPES or width == 0 or height == 0:
        raise ValueError("invalid PNG header")
    has_alpha = color_type in (4, 6)
    if not has_alpha:
        # tRNS chunk gives palette/RGB images transparency
        pos = 33
        while pos + 8 <= len(data):
            clen, cname = struct.unpack(">I4s", data[pos:pos + 8])
            if cname == b"tRNS":
                has_alpha = True
                break
            if cname in (b"IDAT", b"IEND"):
                break
            pos += 12 + clen
    return PngInfo(width, height, bit_depth, COLOR_TYPES[color_type], has_alpha)
