#!/usr/bin/env python3
"""Offline protocol decoders for waveforms captured by ``scope.py capture``.

Works on analog columns (thresholded with hysteresis) and on digital columns
D0..D15 (already 0/1).  Pure Python.

    decode.py cap.csv uart --rx CHAN1 --baud 115200            # or --baud auto
    decode.py cap.csv uart --rx D0 --baud 9600 --parity E --invert
    decode.py cap.csv lin --rx D4 --baud 19200
    decode.py cap.csv can --rx D10 --bitrate 125000
    decode.py cap.csv spi --clk D0 --mosi D1 --miso D2 --cs D3 --mode 0
    decode.py cap.csv i2c --scl D4 --sda D5

Sampling: a decoder needs several samples per bit - UART >= 4 per bit,
SPI/I2C >= 2 per clock half-period.  The scope gives 1000-2000 points per
screen when running; for long frames stop the scope (``capture --single``)
and read ``--points MAXimum`` (up to 1 M points, ~3 min at 57600 Bd).
"""

from __future__ import annotations

import sys

STANDARD_BAUDS = (300, 600, 1200, 2400, 4800, 9600, 14400, 19200, 28800, 38400,
                  57600, 76800, 115200, 230400, 250000, 460800, 500000, 921600, 1000000)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def to_logic(values, threshold=None, hysteresis=None):
    """Schmitt-trigger a column to 0/1.  Holes (None) keep the previous level."""
    vals = [v for v in values if v is not None]
    if not vals:
        return [0] * len(values)
    lo, hi = min(vals), max(vals)
    if set(vals) <= {0, 1}:  # digital column (0/1, int or float)
        threshold = 0.5 if threshold is None else threshold
        hysteresis = 0.0 if hysteresis is None else hysteresis
    threshold = (lo + hi) / 2 if threshold is None else threshold
    hysteresis = 0.1 * (hi - lo) if hysteresis is None else hysteresis
    out, state = [], 1 if (vals[0] > threshold) else 0
    for v in values:
        if v is not None:
            if state and v < threshold - hysteresis / 2:
                state = 0
            elif not state and v > threshold + hysteresis / 2:
                state = 1
        out.append(state)
    return out


def deglitch_bits(t, bits, min_width):
    """Remove pulses shorter than ``min_width`` seconds (slow edges through the
    digital comparator produce 5-15 ns spikes; I2C allows 50 ns spikes)."""
    if not min_width or len(bits) < 3:
        return bits
    dt = _dt(t)
    min_n = max(1, int(round(min_width / dt)))
    out = list(bits)
    i, n = 1, len(out)
    while i < n:
        if out[i] != out[i - 1]:
            j = i
            while j < n and out[j] == out[i]:
                j += 1
            if j < n and j - i < min_n:  # short run followed by a return -> spike
                for k in range(i, j):
                    out[k] = out[i - 1]
            i = j
        else:
            i += 1
    return out


def edges(bits):
    """Indices i where bits[i] != bits[i-1]."""
    return [i for i in range(1, len(bits)) if bits[i] != bits[i - 1]]


def _dt(t):
    return (t[-1] - t[0]) / (len(t) - 1)


# ---------------------------------------------------------------------------
# UART
# ---------------------------------------------------------------------------

def detect_baud(t, bits):
    """Baud from the shortest run between edges, snapped to a standard rate."""
    e = edges(bits)
    if len(e) < 3:
        return None
    runs = sorted(e[i + 1] - e[i] for i in range(len(e) - 1))
    # take a low percentile, robust against single-sample glitches
    shortest = runs[max(0, len(runs) // 20)] * _dt(t)
    raw = 1.0 / shortest
    return min(STANDARD_BAUDS, key=lambda b: abs(b - raw) / b)


def uart(t, bits, baud, data_bits=8, parity="N", stop_bits=1, idle=1, deglitch=None):
    """Decode async serial.  ``idle`` = line level when idle (1 for TTL/RS-232
    after the receiver; 0 for an inverted line).  ``deglitch`` [s] drops
    shorter spikes (default 1/20 bit).  Returns a list of frames."""
    bits = deglitch_bits(t, bits, 1.0 / baud / 20 if deglitch is None else deglitch)
    spb = 1.0 / (baud * _dt(t))
    if spb < 3:
        raise ValueError(f"only {spb:.1f} samples per bit - zoom in / more points")
    n_par = 0 if parity.upper() == "N" else 1
    frame_bits = 1 + data_bits + n_par + stop_bits
    frames, i, n = [], 1, len(bits)
    while i < n:
        if not (bits[i - 1] == idle and bits[i] != idle):
            i += 1
            continue
        start = i - 0.5  # edge is between samples i-1 and i

        def at(k, start=start):
            j = int(start + (k + 0.5) * spb)
            return bits[j] if j < n else None

        if at(frame_bits - 1) is None:
            break  # frame runs past the record
        if at(0) == idle:  # glitch, not a start bit
            i += 1
            continue
        data = [at(1 + k) == idle for k in range(data_bits)]  # mark (1) = idle level, LSB first
        value = sum(1 << k for k, b in enumerate(data) if b)
        errors = []
        if n_par:
            pbit = (at(1 + data_bits) == idle)
            ones = sum(data) + pbit
            if (parity.upper() == "E" and ones % 2) or (parity.upper() == "O" and not ones % 2):
                errors.append("parity")
        if any(at(1 + data_bits + n_par + s) != idle for s in range(stop_bits)):
            errors.append("framing")
        frames.append({"t": t[i], "value": value, "errors": errors})
        i = int(start + (frame_bits - 0.5) * spb) + 1
    return frames


# ---------------------------------------------------------------------------
# LIN
# ---------------------------------------------------------------------------

def _lin_pid_ok(pid):
    i = pid & 0x3F
    p0 = (i ^ (i >> 1) ^ (i >> 2) ^ (i >> 4)) & 1
    p1 = ~((i >> 1) ^ (i >> 3) ^ (i >> 4) ^ (i >> 5)) & 1
    return pid == i | (p0 << 6) | (p1 << 7)


def _lin_sum(values):
    s = 0
    for b in values:
        s += b
        if s > 255:
            s -= 255
    return (~s) & 0xFF


def lin(t, bits, baud, deglitch=None):
    """LIN frames: break (>= 11 bit times low), sync 0x55, PID, data, checksum."""
    bits = deglitch_bits(t, bits, 1.0 / baud / 20 if deglitch is None else deglitch)
    bit_t = 1.0 / baud
    dt = _dt(t)
    breaks, i, n = [], 1, len(bits)
    while i < n:
        if bits[i - 1] == 1 and bits[i] == 0:
            j = i
            while j < n and bits[j] == 0:
                j += 1
            if (j - i) * dt >= 11 * bit_t:
                breaks.append((t[i], t[j - 1] if j < n else t[-1]))
            i = j
        i += 1
    frames = uart(t, bits, baud, deglitch=0)
    out = []
    for k, (b0, b1) in enumerate(breaks):
        nxt = breaks[k + 1][0] if k + 1 < len(breaks) else float("inf")
        fb = [f for f in frames if b1 < f["t"] < nxt]
        if len(fb) < 2:
            continue
        vals = [f["value"] for f in fb]
        sync, pid, rest = vals[0], vals[1], vals[2:]
        rec = {"t": b0, "break_bits": (b1 - b0) / bit_t, "sync_ok": sync == 0x55,
               "pid": pid, "id": pid & 0x3F, "pid_ok": _lin_pid_ok(pid),
               "data": rest[:-1], "checksum": rest[-1] if rest else None}
        if rest:
            rec["classic_ok"] = _lin_sum(rest[:-1]) == rest[-1]
            rec["enhanced_ok"] = _lin_sum([pid] + rest[:-1]) == rest[-1]
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# CAN
# ---------------------------------------------------------------------------

def can_crc15(bits):
    """CRC-15/CAN (poly 0x4599) exactly as in the Bosch CAN 2.0 spec."""
    crc = 0
    for b in bits:
        nxt = b ^ ((crc >> 14) & 1)
        crc = (crc << 1) & 0x7FFF
        if nxt:
            crc ^= 0x4599
    return crc


class _CanReader:
    """Bit reader: sampling at ``sp`` of the bit, re-sync on recessive->dominant
    edges, optional de-stuffing (5 equal bits -> 1 complementary stuff bit)."""

    def __init__(self, bits, start, spb, sp):
        self.bits, self.pos, self.spb, self.sp = bits, float(start), spb, sp
        self.run_val, self.run_len, self.stuff_error = None, 0, False

    def _raw(self):
        b, n = self.bits, len(self.bits)
        lo, hi = int(self.pos - 0.4 * self.spb), int(self.pos + 0.4 * self.spb)
        for k in range(max(1, lo), min(n, hi)):
            if b[k - 1] == 1 and b[k] == 0:  # hard/soft sync on falling edge
                self.pos = float(k)
                break
        idx = int(self.pos + self.sp * self.spb)
        if idx >= n:
            raise EOFError
        self.pos += self.spb
        return b[idx]

    def bit(self, stuffed=True):
        v = self._raw()
        if stuffed and self.run_len == 5:  # this one is a stuff bit
            if v == self.run_val:
                self.stuff_error = True
            self.run_val, self.run_len = v, 1
            v = self._raw()
        if stuffed:
            if v == self.run_val:
                self.run_len += 1
            else:
                self.run_val, self.run_len = v, 1
        return v

    def field(self, n, out, stuffed=True):
        val = 0
        for _ in range(n):
            b = self.bit(stuffed)
            out.append(b)
            val = (val << 1) | b
        return val


def _can_frame(bits, start, spb, sp):
    r = _CanReader(bits, start, spb, sp)
    raw = []
    try:
        r.field(1, raw)                                   # SOF
        ident = r.field(11, raw)
        srr_rtr = r.field(1, raw)
        ide = r.field(1, raw)
        ext = bool(ide)
        if ext:
            ident = (ident << 18) | r.field(18, raw)
            rtr = r.field(1, raw)
            r.field(2, raw)                               # r1, r0
        else:
            rtr = srr_rtr
            r.field(1, raw)                               # r0
        dlc = r.field(4, raw)
        data = [] if rtr else [r.field(8, raw) for _ in range(min(dlc, 8))]
        crc_calc = can_crc15(raw)
        crc = r.field(15, [])
        tail = [r.bit(stuffed=False) for _ in range(10)]  # CRC del, ACK, ACK del, EOF
    except EOFError:
        return None
    return {"id": ident, "ext": ext, "rtr": bool(rtr), "dlc": dlc, "data": data,
            "crc": crc, "crc_ok": crc == crc_calc and not r.stuff_error,
            "stuff_error": r.stuff_error, "ack": tail[1] == 0,
            "form_ok": tail[0] == 1 and tail[2] == 1 and all(tail[3:]),
            "end": int(r.pos)}


def can(t, bits, bitrate, sample_point=0.7, deglitch=None):
    """Decode CAN 2.0A/B frames from a logic line where dominant = 0 (TX/RX of
    a transceiver, or CANL; use --invert for CANH)."""
    bits = deglitch_bits(t, bits, 1.0 / bitrate / 20 if deglitch is None else deglitch)
    spb = 1.0 / (bitrate * _dt(t))
    if spb < 4:
        raise ValueError(f"only {spb:.1f} samples per bit - zoom in / more points")
    frames, i, n = [], 1, len(bits)
    idle = 0
    while i < n:
        if bits[i - 1] == 1:
            idle += 1
        if bits[i - 1] == 1 and bits[i] == 0 and idle >= 6 * spb:  # SOF after idle
            f = _can_frame(bits, i, spb, sample_point)
            if f is None:
                break
            f["t"] = t[i]
            frames.append(f)
            i, idle = max(f["end"], i + 1), 0
            continue
        if bits[i - 1] == 0:
            idle = 0
        i += 1
    return frames


# ---------------------------------------------------------------------------
# SPI
# ---------------------------------------------------------------------------

def spi(t, clk, mosi=None, miso=None, cs=None, mode=0, word_bits=8, msb_first=True,
        cs_active=0, deglitch=0.0):
    """Decode SPI.  Mode 0/3 sample on the rising clock edge, 1/2 on falling.
    Without CS, words are counted from the first sampling edge."""
    if deglitch:
        clk, mosi, miso, cs = (None if x is None else deglitch_bits(t, x, deglitch)
                               for x in (clk, mosi, miso, cs))
    sample_rising = mode in (0, 3)
    words, cur, frame = [], {"mosi": [], "miso": []}, 0
    prev_cs = cs[0] if cs is not None else None
    in_frame = cs is None  # with CS: only frames whose CS edge is in the record
    for i in range(1, len(clk)):
        if cs is not None:
            if cs[i] != prev_cs:
                in_frame = cs[i] == cs_active
                frame += in_frame
                cur = {"mosi": [], "miso": []}
                prev_cs = cs[i]
            if not in_frame:
                continue
        edge = clk[i] != clk[i - 1]
        if not edge or (clk[i] == 1) != sample_rising:
            continue
        if mosi is not None:
            cur["mosi"].append(mosi[i])
        if miso is not None:
            cur["miso"].append(miso[i])
        got = len(cur["mosi"] or cur["miso"])
        if got == word_bits:
            w = {"t": t[i], "frame": frame}
            for name in ("mosi", "miso"):
                b = cur[name]
                if b:
                    seq = b if msb_first else b[::-1]
                    w[name] = int("".join(str(x) for x in seq), 2)
            words.append(w)
            cur = {"mosi": [], "miso": []}
    return words


# ---------------------------------------------------------------------------
# I2C
# ---------------------------------------------------------------------------

def i2c(t, scl, sda, deglitch=50e-9):
    """Decode I2C into events: START, STOP, ADDR (7-bit + R/W), DATA (+ACK/NACK).
    Spikes < ``deglitch`` (I2C allows 50 ns) are removed first - slow open-drain
    edges cross the scope's comparator several times."""
    scl, sda = deglitch_bits(t, scl, deglitch), deglitch_bits(t, sda, deglitch)
    events, bitbuf, in_frame, first = [], [], False, False
    for i in range(1, len(scl)):
        if scl[i] and scl[i - 1]:  # SDA change while SCL high = START / STOP
            if sda[i - 1] and not sda[i]:
                events.append({"t": t[i], "type": "START" if not in_frame else "RESTART"})
                in_frame, first, bitbuf = True, True, []
                continue
            if not sda[i - 1] and sda[i]:
                events.append({"t": t[i], "type": "STOP"})
                in_frame, bitbuf = False, []
                continue
        if in_frame and scl[i] and not scl[i - 1]:  # rising SCL: sample SDA
            bitbuf.append(sda[i])
            if len(bitbuf) == 9:
                byte = int("".join(str(b) for b in bitbuf[:8]), 2)
                ack = "ACK" if bitbuf[8] == 0 else "NACK"
                if first:
                    events.append({"t": t[i], "type": "ADDR", "addr": byte >> 1,
                                   "rw": "R" if byte & 1 else "W", "ack": ack})
                    first = False
                else:
                    events.append({"t": t[i], "type": "DATA", "value": byte, "ack": ack})
                bitbuf = []
    return events


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load(path):
    sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
    from analyze import load_csv
    return load_csv(path)


def _col(cols, name, args, t=None):
    if name is None:
        return None
    if name not in cols:
        raise SystemExit(f"column {name!r} not in CSV (have: {', '.join(cols)})")
    bits = to_logic(cols[name], args.threshold, args.hysteresis)
    return [1 - b for b in bits] if getattr(args, "invert", False) else bits


def _char(v):
    return chr(v) if 32 <= v < 127 else "."


def _cmd_uart(cols, t, args):
    bits = _col(cols, args.rx, args, t)
    baud = detect_baud(t, bits) if args.baud == "auto" else int(args.baud)
    if not baud:
        raise SystemExit("too few edges to detect the baud rate")
    frames = uart(t, bits, baud, args.bits, args.parity, args.stop, deglitch=args.deglitch)
    print(f"UART {baud} Bd {args.bits}{args.parity.upper()}{args.stop}, {len(frames)} frames, "
          f"{1 / (baud * _dt(t)):.1f} samples/bit")
    for f in frames:
        err = f" !{','.join(f['errors'])}" if f["errors"] else ""
        print(f"  {f['t'] * 1e3:10.4f} ms  0x{f['value']:02X}  {_char(f['value'])}{err}")
    text = "".join(_char(f["value"]) for f in frames if not f["errors"])
    if text:
        print(f"  text: {text!r}")


def _cmd_lin(cols, t, args):
    bits = _col(cols, args.rx, args, t)
    frames = lin(t, bits, args.baud, deglitch=args.deglitch)
    print(f"LIN {args.baud} Bd, {len(frames)} frames")
    for f in frames:
        ck = "n/a" if f["checksum"] is None else (
            "enhanced" if f.get("enhanced_ok") else "classic" if f.get("classic_ok") else "BAD")
        data = " ".join(f"{v:02X}" for v in f["data"])
        print(f"  {f['t'] * 1e3:10.4f} ms  break {f['break_bits']:.1f} bit  sync "
              f"{'ok' if f['sync_ok'] else 'BAD'}  ID 0x{f['id']:02X} (PID 0x{f['pid']:02X} "
              f"{'ok' if f['pid_ok'] else 'parity BAD'})  data [{data}]  checksum {ck}")


def _cmd_can(cols, t, args):
    bits = _col(cols, args.rx, args, t)
    frames = can(t, bits, args.bitrate, args.sample_point, deglitch=args.deglitch)
    print(f"CAN {args.bitrate} bit/s, {len(frames)} frames, {1 / (args.bitrate * _dt(t)):.1f} samples/bit")
    for f in frames:
        ident = f"0x{f['id']:08X}" if f["ext"] else f"0x{f['id']:03X}"
        data = "RTR" if f["rtr"] else " ".join(f"{v:02X}" for v in f["data"])
        flags = [k for k, bad in (("CRC", not f["crc_ok"]), ("STUFF", f["stuff_error"]),
                                  ("FORM", not f["form_ok"])) if bad]
        print(f"  {f['t'] * 1e3:10.4f} ms  ID {ident}  DLC {f['dlc']}  [{data}]  CRC 0x{f['crc']:04X}"
              f"  {'ACK' if f['ack'] else 'no-ACK'}" + (f"  !{','.join(flags)}" if flags else "  ok"))


def _cmd_spi(cols, t, args):
    words = spi(t, _col(cols, args.clk, args, t), _col(cols, args.mosi, args, t),
                _col(cols, args.miso, args, t), _col(cols, args.cs, args, t),
                mode=args.mode, word_bits=args.bits, msb_first=not args.lsb_first,
                deglitch=args.deglitch or 0.0)
    print(f"SPI mode {args.mode}, {args.bits}-bit words: {len(words)}")
    for w in words:
        parts = [f"{k.upper()}=0x{w[k]:0{(args.bits + 3) // 4}X}" for k in ("mosi", "miso") if k in w]
        print(f"  {w['t'] * 1e3:10.4f} ms  frame {w['frame']:<3d} " + "  ".join(parts))


def _cmd_i2c(cols, t, args):
    ev = i2c(t, _col(cols, args.scl, args, t), _col(cols, args.sda, args, t),
             **({} if args.deglitch is None else {"deglitch": args.deglitch}))
    print(f"I2C events: {len(ev)}")
    for e in ev:
        if e["type"] == "ADDR":
            d = f"addr 0x{e['addr']:02X} {e['rw']} {e['ack']}"
        elif e["type"] == "DATA":
            d = f"data 0x{e['value']:02X} {e['ack']}"
        else:
            d = e["type"]
        print(f"  {e['t'] * 1e3:10.4f} ms  {d}")


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv")
    p.add_argument("--threshold", type=float, help="volts (default: mid of min/max)")
    p.add_argument("--hysteresis", type=float, help="volts (default: 10 %% of swing)")
    p.add_argument("--deglitch", type=float,
                   help="drop pulses shorter than this [s]; default I2C 50 ns, "
                        "UART/LIN/CAN 1/20 bit, SPI off; 0 = off")
    sub = p.add_subparsers(dest="proto", required=True)
    s = sub.add_parser("uart")
    s.add_argument("--rx", required=True, help="column, e.g. CHAN1 or D0")
    s.add_argument("--baud", default="auto", help="number or 'auto'")
    s.add_argument("--bits", type=int, default=8)
    s.add_argument("--parity", default="N", choices=list("NEOneo"))
    s.add_argument("--stop", type=int, default=1)
    s.add_argument("--invert", action="store_true", help="idle-low line")
    s = sub.add_parser("lin")
    s.add_argument("--rx", required=True)
    s.add_argument("--baud", type=int, default=19200)
    s.add_argument("--invert", action="store_true")
    s = sub.add_parser("can")
    s.add_argument("--rx", required=True, help="logic line, dominant = low (TX/RX/CANL)")
    s.add_argument("--bitrate", type=int, default=500000)
    s.add_argument("--sample-point", type=float, default=0.7)
    s.add_argument("--invert", action="store_true", help="dominant-high line (CANH)")
    s = sub.add_parser("spi")
    s.add_argument("--clk", required=True)
    s.add_argument("--mosi")
    s.add_argument("--miso")
    s.add_argument("--cs")
    s.add_argument("--mode", type=int, default=0, choices=[0, 1, 2, 3])
    s.add_argument("--bits", type=int, default=8)
    s.add_argument("--lsb-first", action="store_true")
    s = sub.add_parser("i2c")
    s.add_argument("--scl", required=True)
    s.add_argument("--sda", required=True)
    args = p.parse_args(argv)

    cols = _load(args.csv)
    t = cols.pop("time_s")
    {"uart": _cmd_uart, "lin": _cmd_lin, "can": _cmd_can, "spi": _cmd_spi, "i2c": _cmd_i2c}[args.proto](cols, t, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
