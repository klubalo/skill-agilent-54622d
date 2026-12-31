#!/usr/bin/env python3
"""Scope-native pixel-memory images (PMEM0-2) for the Agilent 54622D.

The scope renders a stored bitmap ONLY when the file is exactly its own
native format - everything else is refused with ``+107 "Invalid trace file"``
when the memory is displayed:

* 1024 x 256 pixels, 1 bit per pixel (MSB first, 128 B per row)
* TIFF, big-endian (``MM\\x00\\x2a``), IFD at offset 8, 12 tags
* compression 32773 (PackBits), photometric 0 (WhiteIsZero: sample 0 = WHITE,
  sample 1 = BLACK), resolution 79/1 in XRes and YRes
* the strip holds one independent PackBits stream per row (TIFF 6.0 would
  allow one stream per strip; the scope also writes such files and decodes
  both, so always decode the strip as ONE stream)
* every encoded row must be at most 129 B - the scope's row decoder refuses
  a longer one with +107 "Invalid trace file" and draws nothing (the file is
  still stored, verbatim, so the error only shows up when the memory is
  displayed).  Several literal runs in one row are fine; it is the SIZE of
  the row that matters.  A 128 B row always fits (as one literal run it costs
  129 B), so the encoder computes the shortest encoding it can.

``native_tiff()`` builds such a file from a packed 1-bit frame.  The scope
stores it VERBATIM - a written file reads back byte-identical over GPIB
(RS-232 appends one byte of any value) - but it does not validate it at
write time: a broken strip is accepted and only fails at render time.
Over RS-232 a block must also carry a 0xFF byte at least every 2000 bytes
(see :data:`RS232_MAX_RUN` and :func:`rs232_tiff`).

The GPIB limit
--------------
The scope's input buffer takes one EOI-terminated transfer of 2048 B, so a
native TIFF of at most 2031 B fits (``:DISP:DATA `` + ``#4xxxx`` + payload +
NL = 2048 B; 2030 B is the conservative value used here).  A bigger picture
does NOT fit - and it cannot be split inside one transfer (a chunk without EOI
never completes, a chunk with EOI ends the program message early).

``split_bands()`` is the way around it: PMEM0, PMEM1 and PMEM2 are three
independent 1024x256 layers that the scope ORs together on the screen (white
is transparent - it does not erase another memory's ink).  A picture is split
by ROWS over the three memories, each memory keeping its rows at their
natural offset, and all three are displayed at once.  The screen then shows
the original picture, pixel for pixel (verified against the
``:DISPlay:DATA? TIFF,GRATicule`` oracle, which is itself a native TIFF of
the trace area and maps 1:1 onto the 1024x256 frame).

Capacity: 3 memories x 2030 B, minus the 686 B header/blank-row overhead each
memory pays again -> a picture up to 4718 B as one native TIFF over GPIB.
That is a TRANSFER limit, not a memory limit: the scope itself stores TIFFs
of up to ~31 kB in a pixel memory (its own backup files), and ``:MERGe``
copies a finished display into a memory as one native TIFF (measured 2999 B
for a 1024x256 picture).  A denser picture therefore still fits - in chunks:
``chunk_rows()`` cuts it into pieces that fit one transfer, each piece is
written into PMEM1, the display shows PMEM0 (the accumulator) and PMEM1, and
``:MERGe PMEMory0`` folds the result back into PMEM0.  A full-screen noise
picture (33198 B) was sent that way and came out pixel-exact.
"""

from __future__ import annotations

import struct

PMEM_W = 1024
PMEM_H = 256
ROW_BYTES = PMEM_W // 8
FRAME_BYTES = ROW_BYTES * PMEM_H

#: biggest native TIFF that fits one GPIB transfer (2031 B fits exactly)
MAX_TIFF = 2030
#: bytes of TIFF header before the strip (8 + 2 + 12*12 + 4 + 8 + 8 + 8)
TIFF_HEADER = 174
#: a white row costs one 2-byte PackBits run
BLANK_ROW_COST = 2
#: pixel memories the scope has (PMEM0-2 = INTERN_0-2)
MAX_MEMORIES = 3
#: biggest encoded row the scope's decoder accepts (measured 2026-12-05:
#: 129 B is drawn, 130 B -> +107 "Invalid trace file" and a blank screen)
MAX_ROW_BYTES = 129


# --------------------------------------------------------------------- codec
def packbits_row(row: bytes) -> bytes:
    """PackBits-encode one row (TIFF 6.0, per-row stream).

    The scope's row decoder refuses a row whose encoded stream is longer than
    :data:`MAX_ROW_BYTES` (129 B): the file is stored verbatim, but the memory
    then draws nothing and the scope reports +107 "Invalid trace file"
    (measured 2026-12-05 - 129 B is drawn, 130 B is refused; several literal
    runs in one row are fine, so the limit is the row SIZE, not its shape).

    A 128 B row always fits - as one literal run it costs 129 B - but a naive
    run-based encoder can be one byte over (e.g. ``L22 R2 L104`` = 130 B for
    scattered ink).  So the encoding is computed by a dynamic program that
    minimises the size: repeats where they pay, literals everywhere else.
    """
    n = len(row)
    if n > 128:
        raise ValueError(f"a row of {n} B cannot be encoded in "
                         f"{MAX_ROW_BYTES} B - the scope's format is 1024 px "
                         f"wide (128 B per row)")
    if n == 0:
        return b""
    INF = 1 << 30
    best = [0] * (n + 1)            # best[i] = size of the cheapest row[i:]
    lit_end = [0] * (n + 1)         # end of the literal run chosen at i
    rep_len = [0] * (n + 1)         # length of the repeat run chosen at i
    # sm_val[i] = min over j >= i of (j + best[j]), sm_arg[i] = its position.
    # A literal run i..j-1 costs 1 + (j - i) + best[j] = 1 - i + (j+best[j]).
    sm_val = [0] * (n + 2)
    sm_arg = [0] * (n + 2)
    sm_val[n] = n + best[n]
    sm_arg[n] = n
    # runs[i] = length of the run of equal bytes starting at i (O(n); a
    # scan per position was O(n^2) - 8 k steps for every blank row)
    runs = [1] * (n + 1)
    for i in range(n - 2, -1, -1):
        if row[i] == row[i + 1]:
            runs[i] = runs[i + 1] + 1
    for i in range(n - 1, -1, -1):
        j = sm_arg[i + 1]
        lit_cost = 1 + (j - i) + best[j]
        run = runs[i]
        rep_cost = INF
        if run >= 2:
            # best[] is non-increasing, so the longest repeat is the cheapest
            rep_cost = 2 + best[i + run]
        if rep_cost <= lit_cost:
            best[i] = rep_cost
            rep_len[i] = run
        else:
            best[i] = lit_cost
            lit_end[i] = j
        v = i + best[i]
        if v < sm_val[i + 1]:
            sm_val[i] = v
            sm_arg[i] = i
        else:
            sm_val[i] = sm_val[i + 1]
            sm_arg[i] = sm_arg[i + 1]
    out = bytearray()
    i = 0
    while i < n:
        if rep_len[i]:
            r = rep_len[i]
            out.append(257 - r)
            out.append(row[i])
            i += r
        else:
            j = lit_end[i]
            out.append(j - i - 1)
            out += row[i:j]
            i = j
    assert len(out) <= MAX_ROW_BYTES, f"row of {n} B encodes to {len(out)} B"
    return bytes(out)


def packbits_rows(raw: bytes, rowbytes: int = ROW_BYTES) -> bytes:
    """PackBits-encode a frame, one independent stream per row."""
    out = bytearray()
    for off in range(0, len(raw), rowbytes):
        out += packbits_row(raw[off:off + rowbytes])
    return bytes(out)


def native_tiff(w: int, h: int, raw: bytes) -> bytes:
    """Build the scope's native TIFF (12 tags, MM, PackBits, photometric 0)."""
    return tiff_with_strip(w, h, packbits_rows(raw, w // 8))


def tiff_with_strip(w: int, h: int, strip: bytes) -> bytes:
    """Native TIFF around an already encoded PackBits strip."""
    ifd_off = 8
    xres_off = ifd_off + 2 + 12 * 12 + 4
    yres_off = xres_off + 8
    strip_off = yres_off + 8
    tags = [(256, 3, 1, w), (257, 3, 1, h), (258, 3, 1, 1), (259, 3, 1, 32773),
            (262, 3, 1, 0), (273, 4, 1, strip_off), (277, 3, 1, 1),
            (278, 4, 1, h), (279, 4, 1, len(strip)), (282, 5, 1, xres_off),
            (283, 5, 1, yres_off), (296, 3, 1, 2)]
    out = bytearray(b"MM\x00\x2a" + struct.pack(">I", ifd_off))
    out += struct.pack(">H", 12)
    for tag, typ, cnt, val in tags:
        out += struct.pack(">HHI", tag, typ, cnt)
        out += struct.pack(">HH", val, 0) if typ == 3 else struct.pack(">I", val)
    out += struct.pack(">I", 0)          # no next IFD
    out += struct.pack(">II", 79, 1)     # XRes
    out += struct.pack(">II", 79, 1)     # YRes
    out += strip
    return bytes(out)


def decode_native(tiff: bytes):
    """Decode a native TIFF -> (width, height, packed 1-bit frame).

    The strip is decoded as ONE PackBits stream, which is correct both for
    the scope's per-row files and for its continuous ones.
    """
    if tiff[:4] != b"MM\x00\x2a":
        raise ValueError("not a big-endian TIFF")
    ifd_off = struct.unpack_from(">I", tiff, 4)[0]
    ntags = struct.unpack_from(">H", tiff, ifd_off)[0]
    tags = {}
    for i in range(ntags):
        off = ifd_off + 2 + 12 * i
        tag, typ, cnt = struct.unpack_from(">HHI", tiff, off)
        if typ == 3:
            val = struct.unpack_from(">H", tiff, off + 8)[0]
        else:
            val = struct.unpack_from(">I", tiff, off + 8)[0]
        tags[tag] = val
    w, h = tags[256], tags[257]
    bps = tags.get(258, 1)
    comp = tags.get(259, 1)
    if comp != 32773:
        raise ValueError(f"compression {comp} is not PackBits")
    if bps != 1:
        raise ValueError(f"{bps} bits per pixel is not the native format")
    strip = tiff[tags[273]:tags[273] + tags[279]]
    raw = bytearray()
    i = 0
    while i < len(strip):
        n = strip[i]
        i += 1
        if n <= 127:
            raw += strip[i:i + n + 1]
            i += n + 1
        elif n >= 129:
            if i >= len(strip):          # truncated / corrupt strip
                break
            raw += bytes([strip[i]]) * (257 - n)
            i += 1
        # 128 is a no-op
    need = w // 8 * h
    if len(raw) < need:
        raise ValueError(f"strip decodes to {len(raw)} B, need {need}")
    return w, h, bytes(raw[:need])


# -------------------------------------------------------------------- RS-232
#: Longest stretch without a 0xFF byte that a binary block may carry over
#: RS-232.  Measured 2026-12-06 (54622D A.02.31, 57600 Bd, DTR): after 2000
#: block bytes without a 0xFF the scope inserts a 0x00 into what it receives,
#: so such a trace is stored one byte longer and corrupt (+107 "Invalid trace
#: file" when displayed, nothing drawn).  Every 0xFF restarts the count; the
#: ASCII command in front of the block does not count.  Pacing (down to 16 B
#: per 20 ms), the scope's fast LF setting and the block size make no
#: difference, CTS never drops, and GPIB is not affected (a 2021 B block
#: without 0xFF is stored intact).  200 B of margin here.
#: Re-measured 2026-12-07 on Linux (same scope, /dev/ttyUSB1, 57600 Bd DTR),
#: which kills the first attribution to the WINDOWS FTDI driver: 1995 B in a
#: row intact, 2097 B broken (the stored raster then 462 B short of 32768 and
#: the scope itself answers +107 "Invalid trace file"), so the 0x00 is the
#: scope's own, identical on both OSes.  An early Linux reading that looked
#: intact was one lucky sample - the scope had re-split a repeat token
#: (``c6 00`` -> ``ff 00 c8 00``, 59 zeros -> 2 + 57) - and did not repeat.
RS232_MAX_RUN = 1800


def max_run(data: bytes) -> int:
    """Longest stretch of ``data`` without a 0xFF byte."""
    return max(len(part) for part in data.split(b"\xff"))


def packbits_row_ff(row: bytes) -> bytes | None:
    """An encoding of ``row`` that contains a 0xFF byte, or None.

    0xFF is the header of a 2-byte repeat, so any two equal neighbouring
    bytes can carry one (``FF v``); the rest of the row is encoded around
    them (+2..3 B).  None when the row has no equal neighbours, or when every
    such encoding is over :data:`MAX_ROW_BYTES` (a pair in the middle of an
    otherwise literal 128 B row costs 130 B).
    """
    enc = packbits_row(row)
    if 0xFF in enc:
        return enc
    best = None
    for k in _pair_starts(row):
        cand = (packbits_row(row[:k]) + bytes((0xFF, row[k]))
                + packbits_row(row[k + 2:]))
        if len(cand) <= MAX_ROW_BYTES and (best is None or len(cand) < len(best)):
            best = cand
            if len(best) <= len(enc) + 2:
                break
    return best


def _pair_starts(row: bytes) -> list[int]:
    """Where an ``FF v`` token can start: both ends of every run of two or
    more equal bytes."""
    out, i, n = [], 0, len(row)
    while i < n - 1:
        j = i
        while j + 1 < n and row[j + 1] == row[i]:
            j += 1
        if j > i:
            out += sorted({i, j - 1})
        i = j + 1
    return out


def rs232_strip(raw: bytes, lead: int = TIFF_HEADER,
                limit: int = RS232_MAX_RUN) -> bytes:
    """PackBits strip of ``raw`` (one stream per row) with a 0xFF byte at
    least every ``limit`` bytes, counting ``lead`` bytes of header before it.

    Rows are encoded as usual; where a stretch would grow too long, the
    LATEST row since the previous 0xFF that can carry one is re-encoded with
    it (see :func:`packbits_row_ff`), so only a few rows change.  Raises
    ValueError when no row in such a stretch can carry a 0xFF - ~14 rows in
    a row without two equal neighbouring bytes, i.e. noise.
    """
    rows = [raw[o:o + ROW_BYTES] for o in range(0, len(raw), ROW_BYTES)]
    enc = [packbits_row(r) for r in rows]
    start = [0] * len(rows)         # stretch length when row y begins
    run, last, y = lead, -1, 0
    while y < len(enc):
        start[y] = run
        e = enc[y]
        first = e.find(0xFF)
        if first >= 0 and run + first <= limit:
            run, last = len(e) - 1 - e.rindex(0xFF), y
        elif first < 0 and run + len(e) <= limit:
            run += len(e)
        else:
            j, v = _latest_ff_row(rows, start, y if first < 0 else y - 1,
                                  last, limit)
            enc[j] = v
            run, last, y = len(v) - 1 - v.rindex(0xFF), j, j + 1
            continue
        y += 1
    return b"".join(enc)


def _latest_ff_row(rows, start, hi: int, lo: int, limit: int):
    """The latest row in ``hi`` down to ``lo + 1`` that can carry a 0xFF
    early enough: (row index, its encoding)."""
    for j in range(hi, lo, -1):
        v = packbits_row_ff(rows[j])
        if v is not None and start[j] + v.find(0xFF) <= limit:
            return j, v
    raise ValueError(
        f"rows {lo + 1}..{hi} have no two equal neighbouring bytes to carry "
        f"the 0xFF that RS-232 needs every {limit} B - write this picture "
        f"over GPIB")


def rs232_tiff(tiff: bytes, limit: int = RS232_MAX_RUN) -> bytes:
    """``tiff`` made safe to write over RS-232 (see :data:`RS232_MAX_RUN`).

    Returned unchanged when no stretch is too long.  Otherwise the same
    pixels come back as a native TIFF whose strip carries enough 0xFF bytes
    (a few rows re-encoded, a few bytes longer).  Raises ValueError for a
    file that is not a 1024x256 native TIFF, or whose pixels cannot carry
    the 0xFF bytes (:func:`rs232_strip`).
    """
    if max_run(tiff) <= limit:
        return tiff
    w, h, raw = decode_native(tiff)
    if (w, h) != (PMEM_W, PMEM_H):
        raise ValueError(f"a {w}x{h} TIFF is not a pixel-memory trace")
    out = tiff_with_strip(w, h, rs232_strip(raw, limit=limit))
    assert max_run(out) <= limit and decode_native(out)[2] == raw
    return out


# -------------------------------------------------------------------- frames
def frame_from_fn(fn, w: int = PMEM_W, h: int = PMEM_H) -> bytes:
    """Build a packed 1-bit frame from a predicate ``fn(x, y) -> bool``.

    ``True`` = BLACK (sample 1, the scope's photometric 0 = WhiteIsZero).
    """
    rowbytes = w // 8
    out = bytearray()
    for y in range(h):
        row = bytearray(rowbytes)
        for x in range(w):
            if fn(x, y):
                row[x // 8] |= 0x80 >> (x % 8)
        out += row
    return bytes(out)


def frame_from_rows(rows, w: int = PMEM_W) -> bytes:
    """Build a frame from rows of 0/1 values (lists of ints or bytes)."""
    rowbytes = w // 8
    out = bytearray()
    for row in rows:
        buf = bytearray(rowbytes)
        for x, val in enumerate(row):
            if val:
                buf[x // 8] |= 0x80 >> (x % 8)
        out += buf
    return bytes(out)


def frame_from_image(path: str, w: int = PMEM_W, h: int = PMEM_H,
                     invert: bool = False) -> bytes:
    """Build a frame from an image file (PNG/JPEG...), dark = BLACK.

    Uses PIL when it is installed; the image is scaled to the frame and
    thresholded.  ``invert`` swaps dark and light.
    """
    try:
        from PIL import Image
    except ImportError as exc:                      # pragma: no cover
        raise RuntimeError("frame_from_image needs Pillow") from exc
    with Image.open(path) as im:
        grey = im.convert("L").resize((w, h), Image.LANCZOS)
        data = grey.load()
        rowbytes = w // 8
        out = bytearray()
        for y in range(h):
            row = bytearray(rowbytes)
            for x in range(w):
                dark = data[x, y] < 128
                if invert:
                    dark = not dark
                if dark:
                    row[x // 8] |= 0x80 >> (x % 8)
            out += row
    return bytes(out)


def as_frame(data: bytes) -> bytes:
    """Accept a native TIFF or a packed 1-bit frame -> the packed frame."""
    if data[:4] == b"MM\x00\x2a":
        return decode_native(data)[2]
    if len(data) == FRAME_BYTES:
        return data
    raise ValueError(f"expected a native TIFF or a {FRAME_BYTES} B frame, "
                     f"got {len(data)} B")


# ------------------------------------------------------------------- banding
def row_costs(raw: bytes, rowbytes: int = ROW_BYTES) -> list[int]:
    """Encoded size of every row (bytes of PackBits)."""
    return [len(packbits_row(raw[off:off + rowbytes]))
            for off in range(0, len(raw), rowbytes)]


def band_tiff(raw: bytes, rows) -> bytes:
    """Native TIFF with only these rows; the other rows stay blank.

    The blank rows cost 2 B each, so a band always has the same shape
    (1024x256) and its rows keep their natural offset - which is what makes
    the picture come back at the right place.
    """
    keep = set(rows)
    frame = bytearray()
    for y in range(PMEM_H):
        if y in keep:
            frame += raw[y * ROW_BYTES:(y + 1) * ROW_BYTES]
        else:
            frame += bytes(ROW_BYTES)
    return native_tiff(PMEM_W, PMEM_H, bytes(frame))


def chunk_rows(raw: bytes, budget: int = MAX_TIFF) -> list[tuple[int, ...]]:
    """Split a frame into row chunks whose native TIFF fits one transfer.

    Used by the ``:MERGe`` accumulation route: the chunks are sent one by one
    and merged on the scope, so a picture of ANY size can be sent over GPIB.
    """
    cap = budget - TIFF_HEADER - BLANK_ROW_COST * PMEM_H
    costs = row_costs(raw)
    chunks: list[tuple[int, ...]] = []
    cur: list[int] = []
    tot = 0
    for y in range(PMEM_H):
        w = costs[y] - BLANK_ROW_COST
        if cur and tot + w > cap:
            chunks.append(tuple(cur))
            cur, tot = [], 0
        cur.append(y)
        tot += w
    if cur:
        chunks.append(tuple(cur))
    return chunks


def band_capacity(max_bands: int = MAX_MEMORIES,
                  budget: int = MAX_TIFF) -> int:
    """Biggest picture (as one native TIFF) that fits in ``max_bands`` memories.

    Every memory pays the header and its blank rows again, so the usable
    picture grows by only ~1344 B per extra memory.
    """
    overhead = TIFF_HEADER + BLANK_ROW_COST * PMEM_H
    return max_bands * budget - (max_bands - 1) * overhead


def pack_rows(weights: list[int], nbins: int, cap: int):
    """Greedy row packing: heaviest row first into the lightest bin that fits.

    Returns (bins, ok); ``bins`` is a list of row-index lists.  The greedy
    rule is not optimal (bin packing is NP-hard), so a picture may need one
    memory more than strictly necessary - never fewer.
    """
    bins: list[list[int]] = [[] for _ in range(nbins)]
    loads = [0] * nbins
    for r in sorted(range(len(weights)), key=lambda r: -weights[r]):
        for b in sorted(range(nbins), key=lambda b: loads[b]):
            if loads[b] + weights[r] <= cap:
                bins[b].append(r)
                loads[b] += weights[r]
                break
        else:
            return bins, False
    return bins, True


def split_bands(raw: bytes, budget: int = MAX_TIFF,
                max_bands: int = MAX_MEMORIES) -> list[tuple[tuple[int, ...], bytes]]:
    """Split a frame into as few native TIFFs as possible (rows per band).

    Rows are handed to the memories greedily (heaviest row first, into the
    lightest memory that still fits).  Every band keeps its rows at their
    natural offset, so displaying all of them reproduces the picture exactly.

    As few memories as possible are used: a picture that fits one transfer
    stays in ONE memory - and a single memory on the screen is drawn exactly,
    while several overlays can come out partly drawn (see ``scope.py``).

    Returns [(rows, tiff), ...]; raises ValueError when the picture does not
    fit (then it needs RS-232).
    """
    if len(raw) != FRAME_BYTES:
        raise ValueError(f"frame must be {FRAME_BYTES} B, got {len(raw)} B")
    costs = row_costs(raw)
    weights = [c - BLANK_ROW_COST for c in costs]
    cap = budget - TIFF_HEADER - BLANK_ROW_COST * PMEM_H
    for nbins in range(1, max_bands + 1):
        bins, ok = pack_rows(weights, nbins, cap)
        if ok:
            break
    else:
        need = TIFF_HEADER + sum(costs)
        raise ValueError(
            f"picture needs {need} B of trace memory; {max_bands} memories "
            f"hold {band_capacity(max_bands, budget)} B - send it in chunks "
            f"and merge it on the scope (pmem.chunk_rows + :MERGe), or over "
            f"RS-232")
    rowbytes = ROW_BYTES
    out = []
    for b, rows in enumerate(bins):
        if not rows:
            continue
        out.append((tuple(sorted(rows)), band_tiff(raw, rows)))
    return out


if __name__ == "__main__":
    # tiny self-demo
    import math

    def wave(x, y):
        v = 0.5 + 0.35 * math.sin(2 * math.pi * 2 * x / PMEM_W)
        return abs(y / 255.0 - v) < 0.004

    pic = frame_from_fn(wave)
    whole = native_tiff(PMEM_W, PMEM_H, pic)
    print(f"whole picture: {len(whole)} B "
          f"({'fits' if len(whole) <= MAX_TIFF else 'too big for one transfer'})")
    try:
        bands = split_bands(pic)
    except ValueError as exc:
        print(exc)
    else:
        for rows, tif in bands:
            print(f"  band rows {rows[0]}..{rows[-1]} ({len(rows)}): "
                  f"{len(tif)} B")
        # the union of the bands must be the original picture
        w, h, merged = decode_native(bands[0][1])
        for rows, tif in bands[1:]:
            _, _, part = decode_native(tif)
            merged = bytes(a | b for a, b in zip(merged, part))
        print(f"union == original: {merged == pic}")
