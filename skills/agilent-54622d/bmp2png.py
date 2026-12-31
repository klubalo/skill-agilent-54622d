#!/usr/bin/env python3
"""Convert the scope's images to PNG: screen BMP (``:DISPlay:DATA? BMP,SCReen``,
``:PRINt? BMP``, PRINT_nn.BMP on the floppy) and TIFF (trace memories,
GRATicule = 1 bit; PRINT_nn.TIF = 512x349 8-bit grey).

Pure Python (zlib only).  Handles uncompressed 1/4/8-bit palettised and
24/32-bit BMPs, which covers what the 54620/40 series produces.

    bmp2png.py screen.bmp|PRINT_02.TIF [out.png]
"""

from __future__ import annotations

import struct
import sys
import zlib


def bmp_to_rgb(data: bytes):
    """Return (width, height, rows) with rows = list of bytes (RGB, top-down)."""
    if data[:2] != b"BM":
        raise ValueError("not a BMP file")
    pix_off = struct.unpack_from("<I", data, 10)[0]
    hdr = struct.unpack_from("<I", data, 14)[0]
    w, h, _planes, bpp, comp = struct.unpack_from("<iiHHI", data, 18)
    if comp not in (0, 3):
        raise ValueError(f"compressed BMP (type {comp}) not supported")
    top_down = h < 0
    h = abs(h)
    palette = []
    if bpp <= 8:
        ncol = struct.unpack_from("<I", data, 46)[0] or (1 << bpp)
        base = 14 + hdr
        palette = [(data[base + 4 * i + 2], data[base + 4 * i + 1], data[base + 4 * i])
                   for i in range(ncol)]
    stride = ((w * bpp + 31) // 32) * 4
    rows = []
    for y in range(h):
        src = pix_off + y * stride
        line = data[src:src + stride]
        out = bytearray()
        if bpp == 24 or bpp == 32:
            step = bpp // 8
            for x in range(w):
                b, g, r = line[x * step:x * step + 3]
                out += bytes((r, g, b))
        else:
            per = 8 // bpp
            mask = (1 << bpp) - 1
            for x in range(w):
                byte = line[x // per]
                idx = (byte >> (8 - bpp * (x % per + 1))) & mask
                out += bytes(palette[idx])
        rows.append(bytes(out))
    if not top_down:
        rows.reverse()
    return w, h, rows


def rgb_to_png(w: int, h: int, rows) -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + r for r in rows)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def bmp_to_png(data: bytes) -> bytes:
    return rgb_to_png(*bmp_to_rgb(data))


def _packbits(data: bytes) -> bytes:
    out, i = bytearray(), 0
    while i < len(data):
        n = data[i]
        i += 1
        if n < 128:
            out += data[i:i + n + 1]
            i += n + 1
        elif n > 128:
            out += bytes([data[i]]) * (257 - n)
            i += 1
    return bytes(out)


def tiff_bitmap(data: bytes):
    """(width, height, bits_per_sample, raw pixel bytes) of the scope's TIFFs
    (trace memories, GRATicule: 1-bit, PackBits or uncompressed, one IFD)."""
    bo = ">" if data[:2] == b"MM" else "<"
    off = struct.unpack_from(bo + "I", data, 4)[0]
    tags = {}
    for i in range(struct.unpack_from(bo + "H", data, off)[0]):
        tag, typ, cnt, val = struct.unpack_from(bo + "HHII", data, off + 2 + 12 * i)
        if typ == 3 and cnt == 1 and bo == ">":
            val >>= 16
        elif typ == 3 and cnt == 1:
            val &= 0xFFFF
        if cnt > 1 and tag in (273, 279):  # strip arrays stored elsewhere
            fmt = "H" if typ == 3 else "I"
            val = list(struct.unpack_from(f"{bo}{cnt}{fmt}", data, val))
        tags[tag] = val
    offs = tags[273] if isinstance(tags[273], list) else [tags[273]]
    lens = tags[279] if isinstance(tags[279], list) else [tags[279]]
    raw = b"".join(data[o:o + n] for o, n in zip(offs, lens))
    if tags.get(259, 1) == 32773:
        raw = _packbits(raw)
    return tags[256], tags[257], tags.get(258, 1), raw


def tiff_to_png(data: bytes) -> bytes:
    """Scope TIFF -> PNG: 1-bit (trace memories, GRATicule) or 8-bit grey
    (screen prints, e.g. PRINT_nn.TIF on the floppy, 512x349)."""
    w, h, bps, raw = tiff_bitmap(data)
    rows = []
    if bps == 1:
        stride = (w + 7) // 8
        for y in range(h):
            line = raw[y * stride:(y + 1) * stride]
            rows.append(bytes(c for x in range(w) for c in ((255,) * 3 if (line[x // 8] >> (7 - x % 8)) & 1
                                                               else (0,) * 3)))
    elif bps == 8:
        for y in range(h):
            rows.append(bytes(g for v in raw[y * w:(y + 1) * w] for g in (v, v, v)))
    else:
        raise ValueError(f"{bps}-bit TIFF not supported")
    return rgb_to_png(w, h, rows)


def to_png(data: bytes) -> bytes:
    """PNG of a scope screenshot, BMP or TIFF (told apart by the header)."""
    return bmp_to_png(data) if data[:2] == b"BM" else tiff_to_png(data)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    src = argv[0]
    dst = argv[1] if len(argv) > 1 else src.rsplit(".", 1)[0] + ".png"
    with open(src, "rb") as f:
        data = f.read()
    png = to_png(data)
    with open(dst, "wb") as f:
        f.write(png)
    print(f"wrote {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
