#!/usr/bin/env python3
"""Hardware regression test of the skill on the ESP32 test rig (~1.5 min over GPIB).

The ESP32 (MicroPython + siggen.py) generates UART, SPI, I2C, glitches,
patterns (incl. durations), LIN and CAN on GPIOs wired to the scope's D0-D15; every test sets
the scope trigger through the Scope.trigger_* helpers (or searches pulse widths), takes one
acquisition, reads the pod and decodes it with decode.py.  Negative cases
check that a trigger does NOT fire on a non-matching condition.

Which GPIO drives which input comes from pinmap.json (rig.py, measured by
map_pins.py); checks the wiring cannot serve are reported as SKIP.

    python rig_test.py [--esp PORT] [--pinmap FILE] [--only spi i2c ...] [--upload]

The scope setup is saved first and restored at the end; the ESP is left quiet.
"""

from __future__ import annotations

import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import decode  # noqa: E402
from esp_repl import Repl, default_port  # noqa: E402
from rig import Rig, pod  # noqa: E402
from scope import Scope, ScopeError  # noqa: E402

RESULTS = []
RIG: Rig = None  # set in main


def report(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name:34s} {detail}")


def skip(name, why):
    """A check the current wiring cannot run (not counted)."""
    print(f"SKIP  {name:34s} {why}")


def has(name, *roles):
    """True when the rig fills every role; otherwise prints a SKIP."""
    missing = [r for r in roles if not RIG.lines(r)]
    if missing:
        skip(name, f"no {'/'.join(missing)} lines in {os.path.basename(RIG.path)}")
    return not missing


def fires(scope, wait=2.0):
    try:
        scope.acquire_single(timeout=wait)
        return True
    except ScopeError:
        return False


class NoTrigger(Exception):
    pass


def fired_pod(scope, which, points=2000, wait=2.0, max_s=60):
    """Acquire once and read the pod - only if the trigger fired (reading after
    a timed-out :SINGle would hang the link).  Raises NoTrigger otherwise."""
    if not fires(scope, wait):
        raise NoTrigger(f"trigger did not fire within {wait} s")
    return pod_data(scope, which, points, max_s)


def pod_data(scope, which, points=2000, max_s=60):
    scope.max_transfer_s = max_s
    t, bits, _ = scope.capture(which, points=points, check=False)
    return t, bits


def timebase(scope, scale, pos=0.0):
    scope.command(f":TIMebase:SCALe {scale}")
    scope.command(f":TIMebase:POSition {pos}")


# --------------------------------------------------------------------------- tests

def t_map(esp, s):
    """Every mapped GPIO toggles exactly its own Dn line (analog channels: t_analog_src)."""
    for dn, gpio in sorted(RIG.gpio.items(), key=lambda kv: int(kv[0][1:])):
        esp.exec(f"from machine import Pin, PWM; p = PWM(Pin({gpio}), freq=1000, duty_u16=32768)")
        # flash data lines toggle whenever the ESP32 fetches code, RX0/TX0 carry the REPL
        hit = [k for k, v in s.activity(0.3).items() if v["toggling"] and k not in RIG.quiet_lines]
        esp.exec(f"p.deinit(); Pin({gpio}, Pin.OUT, value=0)")
        report(f"map GPIO{gpio} -> {dn}", hit == [dn], str(hit))


def t_uart(esp, s):
    if not has("uart", "ser"):
        return
    ln, g = RIG.lines("ser")[0], RIG.pins("ser")[0]
    esp.exec(f"siggen.uart(tx={g}, baud=115200, text=b'Scope OK\\r\\n', period_ms=5)")
    timebase(s, 200e-6, 800e-6)
    # first start bit after >= 200 us idle: an edge trigger may also fire on a data
    # edge inside a message (scope armed mid-message) and cut the text
    s.trigger_duration({ln: 1}, greater=200e-6, sweep="NORMal")
    t, b = fired_pod(s, pod(ln))  # raises NoTrigger
    fr = decode.uart(t, b[ln], decode.detect_baud(t, b[ln]) or 115200)
    text = bytes(f["value"] for f in fr if not f["errors"])
    report("uart 115200 idle->start trigger + decode", text == b"Scope OK\r\n", repr(text))
    s.trigger_lin(ln, 19200, sweep="NORMal")
    report("lin trigger ignores plain UART", not fires(s, 1.5))


def _spi_gen(sck, mosi, cs, baud=1000000):
    miso = RIG.spare if RIG.spare is not None else 19
    return (f"siggen.spi(sck={sck}, mosi={mosi}, miso={miso}, cs={cs}, baud={baud}, mode=0, "
            f"data=b'\\x12\\x34\\x56\\x78', period_ms=2)")


def t_spi(esp, s):
    if not has("spi", "spi"):
        return
    (clk, mosi, cs), pins = RIG.lines("spi"), RIG.pins("spi")
    esp.exec(_spi_gen(*pins))
    timebase(s, 50e-6, 0)
    s.trigger_spi(clk, mosi, cs, data=b"\x12\x34", sweep="NORMal")
    t, b = fired_pod(s, pod(clk), points="MAXimum")  # raises NoTrigger
    words = decode.spi(t, b[clk], b[mosi], None, b[cs], mode=0)
    got = [w["mosi"] for w in words]
    report("spi trigger 12 34 + decode (MAX)", got == [0x12, 0x34, 0x56, 0x78],
           " ".join(f"{v:02X}" for v in got))
    s.trigger_spi(clk, mosi, cs, data=b"\x34", sweep="NORMal")
    report("spi trigger ignores 2nd byte", not fires(s, 1.5))


def t_i2c(esp, s):
    if not has("i2c", "i2c"):
        return
    (scl, sda), (gc, gd) = RIG.lines("i2c"), RIG.pins("i2c")
    esp.exec(f"siggen.i2c(scl={gc}, sda={gd}, freq=100000, addr=0x50, data=b'\\x12\\x34', period_ms=5)")
    timebase(s, 20e-6, 0)
    s.trigger_i2c(scl, sda, "NACK", sweep="NORMal")
    t, b = fired_pod(s, pod(scl), points="MAXimum")  # raises NoTrigger
    ev = decode.i2c(t, b[scl], b[sda])
    kinds = [(e["type"], e.get("addr"), e.get("ack")) for e in ev]
    report("i2c hw NACK trigger + decode", kinds == [("START", None, None), ("ADDR", 0x50, "NACK"),
                                                     ("STOP", None, None)], str(kinds))
    esp.exec(f"siggen.i2c_bitbang(scl={gc}, sda={gd}, addr=0x50, data=b'\\x12\\x34', read=False, "
             "period_ms=5)")
    timebase(s, 200e-6, 0)
    s.trigger_i2c(scl, sda, "WRITE", addr=0x50, data=0x12, sweep="NORMal")
    t, b = fired_pod(s, pod(scl), points=2000)  # raises NoTrigger
    ev = decode.i2c(t, b[scl], b[sda])
    got = [(e.get("addr"), e.get("value"), e.get("ack")) for e in ev if e["type"] in ("ADDR", "DATA")]
    ok = got == [(0x50, None, "ACK"), (None, 0x12, "ACK"), (None, 0x34, "ACK")]
    detail = str(got)
    if not ok:
        # fired but decoded nothing in 2 of 3 full RS-232 runs (2026-12-07): show
        # the record - a long SCL gap would be an ESP32 (MicroPython) pause
        ed = [i for i in range(1, len(t)) if b[scl][i] != b[scl][i - 1]]
        gap = max((t[j] - t[i] for i, j in zip(ed, ed[1:])), default=0)
        detail += (f"; record {t[0] * 1e3:.2f}..{t[-1] * 1e3:.2f} ms, SCL edges {len(ed)}"
                   + (f" at {t[ed[0]] * 1e6:.0f}..{t[ed[-1]] * 1e6:.0f} us, longest gap {gap * 1e6:.0f} us"
                      if ed else "")
                   + f", SDA edges {sum(b[sda][i] != b[sda][i - 1] for i in range(1, len(t)))}"
                   + f", events {[e['type'] for e in ev]}")
    report("i2c WRITE 0x50/0x12 trigger + decode", ok, detail)
    s.trigger_i2c(scl, sda, "WRITE", addr=0x51, data=0x12, sweep="NORMal")
    report("i2c trigger ignores other address", not fires(s, 1.5))


def t_glitch(esp, s):
    if not has("glitch", "pulse"):
        return
    ln, g = RIG.lines("pulse")[0], RIG.pins("pulse")[0]
    esp.exec(f"siggen.pulses(pin={g}, widths_ns=(25, 50, 100, 200, 1000), gap_ns=2000, period_ms=1)")
    timebase(s, 100e-9, 0)
    for less, greater, expect in ((40e-9, None, (15, 40)), (15e-9, None, None),
                                  (70e-9, 40e-9, (40, 70)), (None, 500e-9, (500, 2000))):
        if greater and not less:
            timebase(s, 500e-9, -500e-9)  # fires at the pulse end: show what precedes
        s.trigger_glitch(ln, less=less, greater=greater, sweep="NORMal")
        ok = fires(s)
        name = f"glitch less={less} greater={greater}"
        if expect is None:
            report(name, not ok, "no trigger expected")
            continue
        if not ok:  # never read data after a timed-out :SINGle
            report(name, False, "trigger did not fire")
            continue
        t, b = pod_data(s, pod(ln), points="MAXimum")
        v = b[ln]
        tr = [(t[i], v[i]) for i in range(1, len(v)) if v[i] != v[i - 1]]
        widths = [(y[0] - x[0]) * 1e9 for x, y in zip(tr, tr[1:]) if x[1] == 1 and y[1] == 0]
        report(name, any(expect[0] <= w <= expect[1] for w in widths),
               f"pulses {[round(w, 1) for w in widths]} ns")


def _group_value(b, i):
    """4-bit value of the pattern lines at sample ``i`` (first line = bit 0)."""
    return sum(b[d][i] << k for k, d in enumerate(RIG.lines("group")))


def _levels(value):
    return {d: (value >> k) & 1 for k, d in enumerate(RIG.lines("group"))}


def t_pattern(esp, s):
    if not has("pattern", "group", "idle"):
        return
    grp = RIG.lines("group")
    esp.exec(f"siggen.pattern(values=tuple(range(16)), pins={RIG.pins('group')}, step_us=100, period_ms=5)")
    timebase(s, 20e-6, 0)
    s.trigger_pattern(_levels(0xA), sweep="NORMal")
    t, b = fired_pod(s, pod(grp[0]), points="MAXimum")  # raises NoTrigger
    i0 = min(range(len(t)), key=lambda i: abs(t[i] - 50e-9))  # just after the trigger
    val = _group_value(b, i0)
    report(f"pattern 0xA on {grp[0]}-{grp[-1]}", val == 0xA, f"value after trigger {val}")
    s.trigger_pattern({RIG.lines("idle")[0]: 1}, sweep="NORMal")  # held low by siggen
    report("pattern never present -> no trigger", not fires(s, 1.5))


def t_lin(esp, s):
    if not has("lin", "ser"):
        return
    ln, g = RIG.lines("ser")[0], RIG.pins("ser")[0]
    esp.exec(f"siggen.lin(tx={g}, baud=19200, frame_id=0x10, data=b'\\x01\\x02\\x03\\x04', period_ms=20)")
    timebase(s, 1e-3, 3e-3)
    s.trigger_lin(ln, 19200, sweep="NORMal")
    t, b = fired_pod(s, pod(ln))  # raises NoTrigger
    fr = decode.lin(t, b[ln], 19200)
    good = (len(fr) == 1 and fr[0]["id"] == 0x10 and fr[0]["pid_ok"]
            and fr[0]["data"] == [1, 2, 3, 4] and fr[0].get("enhanced_ok"))
    report("lin sync-break trigger + decode", good, str(fr[0] if fr else fr))


def t_can(esp, s):
    if not has("can", "pulse"):
        return
    ln, g = RIG.lines("pulse")[0], RIG.pins("pulse")[0]
    esp.exec(f"siggen.can(pin={g}, bitrate=125000, ident=0x123, data=b'\\x11\\x22\\x33\\x44', period_ms=5)")
    timebase(s, 100e-6, 400e-6)
    s.trigger_can(ln, 125000, sweep="NORMal")
    t, b = fired_pod(s, pod(ln))  # raises NoTrigger
    fr = decode.can(t, b[ln], 125000)
    good = (len(fr) == 1 and fr[0]["id"] == 0x123 and fr[0]["data"] == [0x11, 0x22, 0x33, 0x44]
            and fr[0]["crc_ok"] and fr[0]["ack"] and fr[0]["form_ok"])
    report("can SOF trigger + decode", good,
           f"ID 0x{fr[0]['id']:X} {fr[0]['data']} crc_ok={fr[0]['crc_ok']}" if fr else "no frame")


def _segments(t, b, value=0xA):
    """(start, end) in us of every interval where the pattern lines == value (end None = open)."""
    out, start = [], None
    for i in range(len(t)):
        v = _group_value(b, i)
        if v == value and start is None:
            start = t[i] * 1e6
        elif v != value and start is not None:
            out.append((start, t[i] * 1e6))
            start = None
    if start is not None:
        out.append((start, None))
    return out


def t_duration(esp, s):
    if not has("duration", "group"):
        return
    p = pod(RIG.lines("group")[0])
    # pattern 0xA held ~66 / ~217 / ~517 us (50/200/500 + MicroPython overhead)
    esp.exec(f"siggen.pattern(values=(0, 0xA, 0, 0xA, 0, 0xA, 0), pins={RIG.pins('group')}, "
             "durations_us=(100, 50, 100, 200, 100, 500, 100), period_ms=5)")
    timebase(s, 200e-6, 0)
    lv = _levels(0xA)
    cases = [("duration < 100us", dict(less=100e-6), lambda w: w < 100),
             ("duration in 100-300us", dict(less=300e-6, greater=100e-6), lambda w: 100 < w < 300),
             ("duration > 300us", dict(greater=300e-6), lambda w: w > 300)]
    for name, kw, ok_w in cases:
        s.trigger_duration(lv, sweep="NORMal", **kw)
        t, b = fired_pod(s, p)  # raises NoTrigger
        seg = [x for x in _segments(t, b) if x[1] is not None and abs(x[1]) < 3]  # ends at trigger
        w = seg[0][1] - seg[0][0] if seg else None
        report(name + " (fires at end)", w is not None and ok_w(w), f"pattern width {w and round(w)} us")
    s.trigger_duration(lv, timeout=300e-6, sweep="NORMal")
    t, b = fired_pod(s, p)  # raises NoTrigger
    seg = [x for x in _segments(t, b) if x[0] < 0 and (x[1] is None or x[1] > 0)]  # running at 0
    report("duration timeout 300us (fires inside)", seg and 280 < -seg[0][0] < 320,
           f"pattern started {seg and round(-seg[0][0])} us before the trigger")
    s.trigger_duration(lv, greater=700e-6, sweep="NORMal")
    fired = fires(s, 1.5)
    detail = ""
    if fired:
        # fired in 2 of 3 full RS-232 runs (2026-12-07): which 0xA interval held
        # > 700 us (an ESP32 pause stretching the 517 us one?)
        t, b = pod_data(s, p)
        detail = (f"fired; 0xA intervals [us] in {t[0] * 1e6:.0f}..{t[-1] * 1e6:.0f}: "
                  + str([(round(a), None if e is None else round(e)) for a, e in _segments(t, b)]))
    report("duration > 700us never -> no trigger", not fired, detail)


def _rises(t, line):
    return [t[i] * 1e6 for i in range(1, len(line)) if line[i] and not line[i - 1]]


def t_sequence(esp, s):
    if not has("sequence", "spi"):
        return
    clk, mosi, cs = RIG.lines("spi")
    esp.exec(_spi_gen(*RIG.pins("spi")))
    timebase(s, 2e-6, 0)   # SCK starts ~110 us after CS falls - the window shows only the clock
    cs_low = {cs: 0}
    s.trigger_sequence(find_levels=cs_low, trigger_edge=(clk, "POS"), count=5, sweep="NORMal")
    t, b = fired_pod(s, pod(clk), points="MAXimum")  # raises NoTrigger
    before = [r for r in _rises(t, b[clk]) if r <= 0.05]
    report("sequence CS low -> 5th SCK edge", len(before) == 5 and abs(before[-1]) < 0.1,
           f"{len(before)} rises up to t=0")
    s.trigger_sequence(find_levels=cs_low, trigger_edge=(clk, "POS"), count=5,
                       reset_timer=50e-6, sweep="NORMal")
    report("sequence reset timer 50us -> none", not fires(s, 1.5))
    s.trigger_sequence(find_levels=cs_low, trigger_edge=(clk, "POS"), count=5,
                       reset_timer=200e-6, sweep="NORMal")
    report("sequence reset timer 200us -> fires", fires(s))
    s.trigger_sequence(find_levels=cs_low, trigger_edge=(clk, "POS"), count=20,
                       reset_levels={mosi: 1}, sweep="NORMal")
    report("sequence reset on MOSI high -> none", not fires(s, 1.5))
    s.trigger_sequence(find_levels=cs_low, trigger_levels={mosi: 1}, sweep="NORMal")
    t, b = fired_pod(s, pod(clk), points="MAXimum")  # raises NoTrigger
    mos = _rises(t, b[mosi])
    report("sequence CS low -> MOSI high", any(abs(r) < 0.1 for r in mos),
           f"MOSI rises {[round(r, 2) for r in mos[:3]]} us")


def t_i2c_ext(esp, s):
    if not has("i2c_ext", "i2c"):
        return
    (scl, sda), (gc, gd) = RIG.lines("i2c"), RIG.pins("i2c")
    # EEPROM-style read: S, 0x50 W, word addr 0x10, Sr, 0x50 R, data 0x42 0x43, P
    esp.exec("siggen.i2c_frames(['S', (0xA0, True), (0x10, True), 'S', (0xA1, True), "
             f"(0x42, True), (0x43, False), 'P'], scl={gc}, sda={gd}, period_ms=5)")
    timebase(s, 200e-6, 0)
    s.trigger_i2c(scl, sda, "RESTART", sweep="NORMal")
    t, b = fired_pod(s, pod(scl), points="MAXimum", max_s=150)  # raises NoTrigger
    ev = [(e["type"], e.get("addr"), e.get("rw"), e.get("value"), e.get("ack"))
          for e in decode.i2c(t, b[scl], b[sda])]
    want = [("START", None, None, None, None), ("ADDR", 0x50, "W", None, "ACK"),
            ("DATA", None, None, 0x10, "ACK"), ("RESTART", None, None, None, None),
            ("ADDR", 0x50, "R", None, "ACK"), ("DATA", None, None, 0x42, "ACK"),
            ("DATA", None, None, 0x43, "NACK"), ("STOP", None, None, None, None)]
    report("i2c RESTART trigger + decode", ev == want, str(ev) if ev != want else "")
    for qual, val, expect in (("EQUal", 0x43, True), ("EQUal", 0x99, False),
                              ("GREaterthan", 0x50, False), ("LESSthan", 0x50, True)):
        s.trigger_i2c(scl, sda, "EEPROM", data=val, qualifier=qual, sweep="NORMal")
        report(f"i2c EEPROM read data {qual} 0x{val:02X}", fires(s, 1.5) == expect)
    esp.exec(f"siggen.i2c_frames(['S', (0xF2, True), (0x23, True), (0x55, True), 'P'], scl={gc}, "
             f"sda={gd}, period_ms=5)")
    for addr, data, expect in ((0x123, 0x55, True), (0x124, 0x55, False)):
        s.trigger_i2c(scl, sda, "WRITE10", addr=addr, data=data, sweep="NORMal")
        report(f"i2c WRITE10 addr 0x{addr:03X}", fires(s, 1.5) == expect)


def t_spi_timeout(esp, s):
    if not has("spi_timeout", "spi"):
        return
    clk, mosi, _ = RIG.lines("spi")
    esp.exec(_spi_gen(*RIG.pins("spi")))
    timebase(s, 50e-6, 0)
    for data, expect in ((b"", True), (b"4", False)):
        s.trigger_spi(clk, mosi, None, data=data, timeout=20e-6, sweep="NORMal")
        report(f"spi framed by clock timeout, byte {data.hex()}", fires(s, 1.5) == expect)


def t_holdoff(esp, s):
    # bursts of 5 pulses 100/200/300/400/500 ns wide, 100 us apart, every 5 ms.
    # The width of the pulse at t = 0 tells which one triggered.  Without holdoff
    # the scope re-arms within the burst and triggers on any pulse; with a 600 us
    # holdoff the rest of the burst is skipped -> always the first (100 ns) pulse.
    if not has("holdoff", "pulse"):
        return
    ln, g = RIG.lines("pulse")[0], RIG.pins("pulse")[0]
    esp.exec(f"siggen.pulses(pin={g}, widths_ns=(100, 200, 300, 400, 500), gap_ns=100000, period_ms=5)")
    timebase(s, 200e-9, 600e-9)
    s.trigger_edge(ln, "POS", sweep="NORMal")
    seen = {}
    for hold in (60e-9, 600e-6):
        s.command(f":TRIGger:HOLDoff {hold}")
        widths = []
        for _ in range(6):
            s.run()
            time.sleep(0.3)
            s.stop()
            t, b = pod_data(s, pod(ln), points="MAXimum")
            v = b[ln]
            fall = [t[i] for i in range(1, len(v)) if v[i - 1] and not v[i] and t[i] > 0]
            widths.append(round(fall[0] * 1e9, -2) if fall else None)
        seen[hold] = widths
    s.command(":TRIGger:HOLDoff 60e-9")
    report("holdoff 600 us -> always the first pulse of a burst",
           all(w == 100 for w in seen[600e-6]) and any(w != 100 for w in seen[60e-9]),
           f"triggered pulse widths [ns]: no holdoff {seen[60e-9]}, holdoff {seen[600e-6]}")


def t_pulse_width(esp, s):
    if not has("pulse_width", "pulse"):
        return
    ln, g = RIG.lines("pulse")[0], RIG.pins("pulse")[0]
    # bursts of 25/50/100/200/1000 ns pulses 2 us apart, every ~1 ms (thread jitter)
    esp.exec(f"siggen.pulses(pin={g}, widths_ns=(25, 50, 100, 200, 1000), gap_ns=2000, period_ms=1)")
    for kw, lo_ok, hi_ok, label in (
            ({}, 20e-9, 30e-9, "shortest high pulse = 25 ns"),
            ({"longest": True, "hi": 1e-3}, 0.9e-6, 1.1e-6, "longest high pulse = 1 us"),
            ({"polarity": "NEG"}, 1.8e-6, 2.2e-6, "shortest gap = 2 us"),
            ({"polarity": "NEG", "longest": True, "hi": 0.1}, 0.9e-3, 5e-3,
             "longest gap = burst period ~1 ms")):
        r = s.find_pulse_width(ln, wait=0.5, **kw)
        mid = math.sqrt(r[0] * r[1]) if r and 0 < r[0] and r[1] < float("inf") else None
        report(f"pulse-width {label}", mid is not None and lo_ok <= mid <= hi_ok,
               f"{r[0]:.4g} .. {r[1]:.4g} s" if r else "none found")
    r = s.find_pulse_width(ln, longest=True, lo=5e-6, hi=1e-3, wait=0.5)
    report("pulse-width: no high pulse > 5 us -> None", r is None, str(r))


def t_digital_meas(esp, s):
    if not has("digital_meas", "pulse"):
        return
    ln, g = RIG.lines("pulse")[0], RIG.pins("pulse")[0]
    esp.exec(f"siggen.quiet(); from machine import Pin, PWM; p = PWM(Pin({g}), freq=1000, duty_u16=16384)")
    timebase(s, 500e-6, 0)
    s.trigger_edge(ln, "POS", sweep="AUTO")
    s.run()
    time.sleep(1)
    src = "DIGital" + ln[1:]
    got = {q: s.measure(q, src) for q in ("COUNter", "FREQuency", "DUTYcycle", "PWIDth")}
    esp.exec(f"p.deinit(); Pin({g}, Pin.OUT, value=0)")
    ok = (got["COUNter"] and abs(got["COUNter"] - 1000) < 20 and got["FREQuency"]
          and abs(got["FREQuency"] - 1000) < 20 and got["DUTYcycle"] and abs(got["DUTYcycle"] - 25) < 2
          and got["PWIDth"] and abs(got["PWIDth"] - 250e-6) < 10e-6)
    report(f"measurements on a digital channel ({ln} PWM 1 kHz 25 %)", ok,
           " ".join(f"{k}={v:.4g}" for k, v in got.items() if v is not None))


def ext_probe_factor(s):
    """1 or 10: how the EXT GPIO reaches EXT.  EXT has no AutoProbe, so with
    the 1:1 setting a 10:1 probe delivers only 0.33 V and 1 V is never reached.
    Needs the EXT GPIO toggling."""
    s.command(":EXTernal:PROBe 1")
    s.trigger_edge("EXT", "POS", level=1.0, sweep="NORMal")
    return 1 if fires(s, 1.0) else 10


def t_ext(esp, s):
    """EXT trigger input, driven by a GPIO directly (1x) or through a 10:1 probe."""
    if RIG.ext is None:
        skip("ext", f"EXT is not wired to the ESP ({os.path.basename(RIG.path)})")
        return
    ge = RIG.ext
    timebase(s, 200e-6, 0)
    esp.exec(f"siggen.quiet(); from machine import Pin, PWM; p = PWM(Pin({ge}), freq=1000, duty_u16=32768)")
    factor = ext_probe_factor(s)
    s.command(f":EXTernal:PROBe {factor}")
    # level range = +-2 V x probe factor; beyond it the setting reads back unchanged
    # but is clamped (at 1:1 "4 V" still fires on the 3.3 V square)
    yes, no = ((1.0, 1.65, 3.0), (-1.0, 4.0)) if factor == 10 else ((1.0, 1.65), (-1.0,))
    got = {}
    for lev in yes + no:
        s.trigger_edge("EXT", "POS", level=lev, sweep="NORMal")
        got[lev] = fires(s, 1.0)
    report(f"EXT {factor}:1 level: fires at {yes} V, not at {no} V (0/3.3 V square)",
           all(got[v] for v in yes) and not any(got[v] for v in no), str(got))
    # trigger filters on EXT: 50 kHz low-pass (HF reject) and AC coupling (level from the mean)
    # above the 1.65 V mean + ripple of the filtered 300 kHz square (at 1:1 the
    # 2.5 V setting is clamped to the +-2 V range, still above the ripple)
    s.trigger_edge("EXT", "POS", level=2.5, sweep="NORMal")
    res = {}
    for f in (1000, 300000):
        esp.exec(f"p.freq({f})")
        for rej in ("OFF", "HFReject"):
            s.command(f":TRIGger:EDGE:REJect {rej}")
            res[(f, rej)] = fires(s, 1.0)
    s.command(":TRIGger:EDGE:REJect OFF")
    report("EXT HF reject: 1 kHz fires, 300 kHz square blocked", res[(1000, "OFF")] and res[(1000, "HFReject")]
           and res[(300000, "OFF")] and not res[(300000, "HFReject")], str(res))
    esp.exec("p.freq(1000)")
    s.trigger_edge("EXT", "POS", level=-1.0, sweep="NORMal")
    dc = fires(s, 1.0)
    s.command(":TRIGger:EDGE:COUPling AC")
    ac = fires(s, 1.0)
    s.command(":TRIGger:EDGE:COUPling DC")
    report("EXT AC coupling: level -1.0 V fires AC (mean 1.65 - 1.0), not DC (signal >= 0)",
           ac and not dc, f"DC {dc}, AC {ac}")
    esp.exec(f"p.deinit(); Pin({ge}, Pin.OUT, value=0)")
    s.trigger_edge("EXT", "POS", level=1.65, sweep="NORMal")
    report("EXT quiet input -> no trigger", not fires(s, 1.0))
    analog = RIG.esp_analog()
    if not analog:
        skip("EXT slope against an analog channel", "no analog channel wired to the ESP")
        s.command(":EXTernal:PROBe 1")
        return
    ch, ga = analog[-1]
    # slope: the EXT GPIO (bit 0) and the analog channel's GPIO (bit 1) step
    # 00 -> 01 -> 11 -> 10 every 100 us, so the channel is low when EXT rises
    # and high when it falls
    analog_setup(s)
    timebase(s, 50e-6, 0)
    esp.exec(f"siggen.pattern(values=(0, 1, 3, 2), pins=({ge}, {ga}), step_us=100, period_ms=2)")
    for slope, want in (("POS", (0, 1)), ("NEG", (1, 0))):
        s.trigger_edge("EXT", slope, level=1.65, sweep="NORMal")
        fires(s, 1.0)
        seen = []
        for _ in range(3):
            if not fires(s, 1.0):
                seen.append(None)
                continue
            seen.append(tuple(int(float(s.query(f":MEASure:VTIMe? {dt},{ch}")) > 1.65) for dt in (20e-6, 120e-6)))
        report(f"EXT {slope} slope: {ch} {want[0]} at +20 us, {want[1]} at +120 us", all(x == want for x in seen),
               str(seen))
    s.command(":EXTernal:PROBe 1")


def analog_setup(s):
    """The ESP-driven analog channels as 0/3.3 V logic: 1 V/div, thresholds 1.65 V."""
    for ch, _ in RIG.esp_analog():
        n = ch[4:]
        for c in (f":CHANnel{n}:DISPlay 1", f":CHANnel{n}:SCALe 1", f":CHANnel{n}:OFFSet 1.65",
                  f":TRIGger:EDGE:LEVel 1.65,CHANnel{n}"):
            s.command(c)


def logic(s, ch, points=2000):
    t, v, _ = s.capture(ch, points=points, check=False)
    return t, decode.to_logic(v, 1.65)


def on_time(t, tp, bits):
    """Resample a pod column onto the time axis of an analog record."""
    import bisect
    return [bits[min(len(tp) - 1, bisect.bisect_left(tp, ti))] for ti in t]


def bits_on(s, src, t):
    """Logic levels of an analog or digital source on the time axis ``t`` (of
    an analog record of the same acquisition)."""
    if src.startswith("CHAN"):
        return logic(s, src)[1]
    tp, bits, _ = s.capture(pod(src), points=2000, check=False)
    return on_time(t, tp, bits[src])


def level_at(s, src, dt):
    """0/1 of a source ``dt`` seconds after the trigger."""
    if src.startswith("CHAN"):
        return int(num_q(s, f":MEASure:VTIMe? {dt},{src}") > 1.65)
    tp, bits, _ = s.capture(pod(src), points=2000, check=False)
    return on_time([dt], tp, bits[src])[0]


def t_analog_src(esp, s):
    """Serial and pattern triggers with analog sources (thresholds = the
    channels' trigger levels, :TRIG:EDGE:LEV 1.65,CHANn) + decoding analog data.
    The second signal of SPI / I2C / pattern is the other ESP-driven analog
    channel, or a digital line when the rig drives only one."""
    analog = RIG.esp_analog()
    if not analog:
        skip("analog_src", "no analog channel wired to the ESP")
        return
    a0, g0 = analog[0]
    analog_setup(s)
    timebase(s, 500e-6)
    for ch, gpio in analog:  # the map: each GPIO reaches its channel
        s.trigger_edge(ch, "POS", level=1.65, sweep="AUTO")
        esp.exec(f"siggen.quiet(); from machine import Pin, PWM; p = PWM(Pin({gpio}), freq=1000, duty_u16=32768)")
        s.run()
        time.sleep(1)
        f = s.measure("FREQuency", ch)
        esp.exec(f"p.deinit(); Pin({gpio}, Pin.OUT, value=0)")
        report(f"map GPIO{gpio} -> {ch}", f is not None and abs(f - 1000) < 20, f"{f} Hz")
    esp.exec(f"siggen.uart(tx={g0}, baud=115200, period_ms=5)")
    timebase(s, 200e-6, 800e-6)
    s.trigger_duration({a0: 1}, greater=200e-6, sweep="NORMal")
    t, b = (logic(s, a0) if fires(s) else (None, None))
    fr = decode.uart(t, b, decode.detect_baud(t, b) or 115200) if t else []
    text = bytes(f["value"] for f in fr if not f["errors"])
    report(f"UART on {a0}: duration trigger + decode", text == b"Scope OK\r\n", repr(text))

    esp.exec(f"siggen.lin(tx={g0}, baud=19200, frame_id=0x10, data=b'\\x01\\x02\\x03\\x04', period_ms=20)")
    timebase(s, 1e-3, 3e-3)
    s.trigger_lin(a0, 19200, sweep="NORMal")
    t, b = (logic(s, a0) if fires(s) else (None, None))
    fr = decode.lin(t, b, 19200) if t else []
    report(f"LIN on {a0}: sync-break trigger + decode", fr and fr[0]["id"] == 0x10
           and fr[0]["data"] == [1, 2, 3, 4] and fr[0]["enhanced_ok"], str(fr[:1]))

    if not has("analog_src SPI/I2C/pattern", "spi", "i2c", "group"):
        return
    second = analog[1] if len(analog) > 1 else None

    # SPI: clock on a0, MOSI on the 2nd analog channel or the SPI MOSI line, CS on the SPI CS line
    mosi, gm = second or (RIG.lines("spi")[1], RIG.pins("spi")[1])
    cs, gcs = RIG.lines("spi")[2], RIG.pins("spi")[2]
    esp.exec(_spi_gen(g0, gm, gcs, baud=500000))
    timebase(s, 50e-6, 0)  # the frame incl. both CS edges
    s.trigger_spi(a0, mosi, cs, data=b"\x12\x34", sweep="NORMal")
    words = []
    if fires(s):
        t, clk = logic(s, a0)
        words = [w["mosi"] for w in decode.spi(t, clk, bits_on(s, mosi, t), None, bits_on(s, cs, t), mode=0)]
    report(f"SPI clock {a0} / MOSI {mosi} / CS {cs}: trigger + decode", words == [0x12, 0x34, 0x56, 0x78],
           " ".join(f"{w:02X}" for w in words))
    s.trigger_spi(a0, mosi, cs, data=b"\x34", sweep="NORMal")
    report("SPI on analog sources ignores the 2nd byte", not fires(s, 1.0))

    # I2C: SCL on a0, SDA on the 2nd analog channel or the I2C SDA line
    sda, gd = second or (RIG.lines("i2c")[1], RIG.pins("i2c")[1])
    esp.exec(f"siggen.i2c_bitbang(scl={g0}, sda={gd}, addr=0x50, data=b'\\x12\\x34', read=False, period_ms=5)")
    timebase(s, 200e-6, 0)
    s.trigger_i2c(a0, sda, "WRITE", addr=0x50, data=0x12, sweep="NORMal")
    got = []
    if fires(s):
        t, scl = logic(s, a0)
        got = [(e.get("addr"), e.get("value"), e.get("ack")) for e in decode.i2c(t, scl, bits_on(s, sda, t))
               if e["type"] in ("ADDR", "DATA")]
    report(f"I2C SCL {a0} / SDA {sda}: WRITE 0x50/0x12 trigger + decode",
           got == [(0x50, None, "ACK"), (None, 0x12, "ACK"), (None, 0x34, "ACK")], str(got))
    s.trigger_i2c(a0, sda, "WRITE", addr=0x51, data=0x12, sweep="NORMal")
    report("I2C on analog sources ignores another address", not fires(s, 1.0))

    # pattern over three sources: a0, the 2nd analog channel or a digital line, a digital line
    grp, gp = RIG.lines("group"), RIG.pins("group")
    srcs = [(a0, g0), second or (grp[0], gp[0]), (grp[1], gp[1])]
    never = grp[2]  # held low by siggen.pattern
    esp.exec(f"siggen.pattern(values=tuple(range(8)), pins={tuple(g for _, g in srcs)}, step_us=100, period_ms=3)")
    timebase(s, 50e-6, 0)
    want = (1, 0, 1)
    s.trigger_pattern({src: v for (src, _), v in zip(srcs, want)}, sweep="NORMal")
    seen = tuple(level_at(s, src, 2e-5) for src, _ in srcs) if fires(s) else None
    names = " ".join(f"{src}={v}" for (src, _), v in zip(srcs, want))
    report(f"pattern {names} (analog + digital bits)", seen == want, str(seen))
    s.trigger_pattern({**{src: 1 for src, _ in srcs}, never: 1}, sweep="NORMal")
    report("pattern never present -> no trigger", not fires(s, 1.0))


def num_q(s, q):
    return float(s.query(q))


DAC_V0, DAC_VFS = 0.08, 3.32      # siggen.dac(): code 0..255 = ~0.08..3.32 V on this board


def _dac_code(v):
    return max(0, min(255, round((v - DAC_V0) / (DAC_VFS - DAC_V0) * 255)))


def t_threshold(esp, s):
    """Digital threshold against the analog reading: a Dn line and an analog
    channel on the same DAC pad; the DAC steps (~12.7 mV) find where Dn
    switches, approached from below (0->1) and from above (1->0)."""
    shared = RIG.shared_dac()
    if shared is None:
        skip("threshold", "no Dn line shares a DAC pad with an analog channel")
        return
    dn, ch, dac = shared
    n, podn, chn = int(dn[1:]), pod(dn), "CHANnel" + ch[4:]
    esp.exec("siggen.quiet()")
    timebase(s, 1e-3, 0)
    s.command(f":{chn}:DISPlay 1")
    # own trigger and RUN: analog_src leaves the scope STOPPED after :SINGle,
    # and VAVerage of a stopped, re-scaled record is invalid (9.9E37) - 2026-12-06
    s.trigger_edge(ch, "POS", level=1.65, sweep="AUTO")
    s.run()

    def level(c, start):
        # approach from one side only (one REPL round trip for both steps)
        esp.exec(f"siggen.dac({dac}, {start}); siggen.dac({dac}, {c})")
        time.sleep(0.05)
        return int(s.query(":ACTivity?").split(",")[1]) >> n & 1

    def volts(c):
        esp.exec(f"siggen.dac({dac}, {c})")
        time.sleep(0.15)
        return s.measure("VAVerage", ch)

    for th in (1.4, 1.65, 2.5):
        s.command(f":{podn}:THReshold {th}")
        s.command(f":{chn}:SCALe 0.1")
        s.command(f":{chn}:OFFSet {th}")
        lo, hi = _dac_code(th - 0.3), _dac_code(th + 0.3)
        switch = {}
        for name, start in (("rise", lo), ("fall", hi)):
            a, b = lo, hi          # level(a) = 0, level(b) = 1 from this side
            if level(a, start) != 0 or level(b, start) != 1:
                switch[name] = None
                continue
            while b - a > 1:
                m = (a + b) // 2
                a, b = (a, m) if level(m, start) else (m, b)
            va, vb = volts(a), volts(b)
            switch[name] = None if va is None or vb is None else (va + vb) / 2
        rise, fall = switch["rise"], switch["fall"]
        spec = 0.1 + 0.03 * th
        ok = rise is not None and fall is not None and abs((rise + fall) / 2 - th) < spec
        detail = (f"0->1 at {rise:.3f} V, 1->0 at {fall:.3f} V (hysteresis {(rise - fall) * 1e3:.0f} mV), "
                  f"centre {((rise + fall) / 2 - th) * 1e3:+.0f} mV" if ok or (rise and fall) else str(switch))
        report(f"{dn} threshold {th} V vs {ch} (spec +-{spec * 1e3:.0f} mV)", ok, detail)
    s.command(f":{podn}:THReshold 1.65")
    esp.exec("siggen.quiet()")


TESTS = {"map": t_map, "uart": t_uart, "spi": t_spi, "i2c": t_i2c, "glitch": t_glitch,
         "pattern": t_pattern, "duration": t_duration, "sequence": t_sequence,
         "lin": t_lin, "can": t_can, "i2c_ext": t_i2c_ext, "spi_timeout": t_spi_timeout,
         "holdoff": t_holdoff, "pulse_width": t_pulse_width, "digital_meas": t_digital_meas,
         "ext": t_ext, "analog_src": t_analog_src, "threshold": t_threshold}


def main(argv=None) -> int:
    import argparse

    global RIG
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--esp", default=default_port())
    p.add_argument("--pinmap", help="wiring file (default: pinmap.json next to this script)")
    p.add_argument("--only", nargs="+", choices=list(TESTS))
    p.add_argument("--upload", action="store_true", help="copy siggen.py to the board first")
    args = p.parse_args(argv)
    if not args.esp:
        p.error("--esp or $ESP_TESTBENCH_PORT required (no ESP32 board found)")
    RIG = Rig(args.pinmap)
    print(RIG.describe())

    esp = Repl(args.esp)
    if args.upload:
        esp.put(os.path.join(HERE, "siggen.py"))
    esp.soft_reset()  # kills generator threads left by earlier sessions
    esp.exec("import siggen; siggen.quiet()")
    t0 = time.monotonic()
    with Scope.connect() as s:
        s.transport.reset_input()
        orig = s.state()
        try:
            for c in (":POD1:THReshold 1.65", ":POD2:THReshold 1.65",
                      ":POD1:DISPlay 1", ":POD2:DISPlay 1"):
                s.command(c)
            for name in args.only or TESTS:
                try:
                    TESTS[name](esp, s)
                except Exception as exc:  # keep going, report the crash
                    import traceback
                    where = traceback.extract_tb(exc.__traceback__)[-3:]
                    report(f"{name} (crashed)", False,
                           f"{exc!r} at " + " <- ".join(f"{f.name}:{f.lineno}" for f in reversed(where)))
                    s.transport.reset_input()
        finally:
            esp.exec("siggen.quiet()")
            errs = s.restore_state(orig)
            print(f"scope restored{' with errors ' + str(errs) if errs else ''}")
    esp.close()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed in {time.monotonic() - t0:.0f} s"
          + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
