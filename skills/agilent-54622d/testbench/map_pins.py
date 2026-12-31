#!/usr/bin/env python3
"""Find how the ESP32 is wired to the scope: D0..D15, CH1, CH2 and EXT.

Needs MicroPython on the board (``esp_repl``).  Every GPIO that may be driven
gets a PWM in turn:
  - D0..D15: ``:ACTivity?`` shows which line toggles,
  - CH1/CH2: the channel reads the PWM frequency with Vpp >= 1.5 V (a signal
    that is there without the ESP, e.g. the Probe Comp output, is reported as
    ``ch1_idle``/``ch2_idle`` and does not count),
  - EXT: an EXT edge trigger fires in NORMAL sweep (``:TER?``; AUTO sweep
    gives false hits).
UART0 and the flash lines cannot be driven; they are told apart by traffic:
the board printing (TX + flash), the board reading stdin silently (RX), file
system reads (flash only).  EN shows up on a reset pulse.  A line no drivable
GPIO reaches (input-only GPIO34-39, 3V3, GND, nothing) stays in
``unmapped``.  Never drives GPIO6-11.  The scope setup is saved first and
restored.  Writes testbench/pinmap.json.

    python map_pins.py [ESP_PORT]
"""

from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from esp_repl import Repl, default_port  # noqa: E402
from scope import Scope  # noqa: E402

# Output-capable GPIOs of an ESP32 WROOM except UART0 (1/3) and flash (6-11).
DRIVABLE = (0, 2, 4, 5, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 23, 25, 26, 27, 32, 33)
PWM_HZ = 2500      # away from the ~1.2 kHz Probe Comp output and from mains
VPP_MIN = 1.5      # V seen on CH1/CH2 when a 3.3 V square is connected
EXT_LEVEL = 0.15   # V: triggers on 3.3 V through a 1x or a 10:1 probe


def _clear(scope):
    # a lone ":ACTivity" does not reliably clear old edges - read once first
    scope.query(":ACTivity?")
    scope.command(":ACTivity")


def _edges(scope):
    e, lv = (int(v) for v in scope.query(":ACTivity?").split(","))
    return ({f"D{i}" for i in range(16) if e >> i & 1},
            {f"D{i}" for i in range(16) if lv >> i & 1})


def _toggling(scope, window):
    _clear(scope)
    time.sleep(window)
    return _edges(scope)[0]


def _analog(scope, ch):
    scope.command(f":TRIGger:EDGE:SOURce CHANnel{ch}")
    time.sleep(0.25)
    vpp = scope.query_float(f":MEASure:VPP? CHANnel{ch}") or 0.0
    freq = scope.query_float(f":MEASure:FREQuency? CHANnel{ch}") if vpp >= VPP_MIN else None
    return round(vpp, 2), (round(freq) if freq else None)


def _ext_hits(scope, window=0.5):
    scope.query(":TER?")
    hits, end = 0, time.monotonic() + window
    while time.monotonic() < end:
        time.sleep(0.1)
        hits += int(scope.query(":TER?"))
    return hits


def _pwm(repl, g):
    repl.exec(f"p = PWM(Pin({g}), freq={PWM_HZ}, duty_u16=32768)")


def _unpwm(repl, g):
    # after deinit() the pin must become a plain output, otherwise it keeps
    # following a re-used LEDC channel
    repl.exec(f"p.deinit(); Pin({g}, Pin.OUT, value=0)")


def _finish(repl):
    repl._read_until(b"\x04", 10)
    repl._read_until(b"\x04", 3)
    repl._read_until(b">", 2)


def _traffic(scope, repl):
    """UART0 TX / RX and the flash lines, from three kinds of board activity."""
    repl.exec("import time\ntime.sleep_ms(500)\nfor i in range(120): print('U'*100)",
              wait=False)
    time.sleep(0.3)
    _clear(scope)
    time.sleep(1.0)
    printing = _edges(scope)[0]
    _finish(repl)

    # the board answers 0.5 s after the last byte; write() may return only
    # once the bytes are sent (Windows), so the window ends well before that
    repl.exec("import sys, time\nn=len(sys.stdin.read(3000))\ntime.sleep_ms(500)", wait=False)
    time.sleep(0.3)
    _clear(scope)
    repl.s.write(b"U" * 3000)
    time.sleep(0.3)
    reading = _edges(scope)[0]
    _finish(repl)

    repl.exec("import time\nt=time.ticks_ms()\n"
              "while time.ticks_diff(time.ticks_ms(),t)<1500: open('boot.py').read()",
              wait=False)
    time.sleep(0.3)
    _clear(scope)
    time.sleep(0.8)
    flash = _edges(scope)[0]
    _finish(repl)
    return {"tx": sorted(printing - reading - flash), "rx": sorted(reading - printing - flash),
            "flash": sorted(flash)}


def _one(v):
    return v[0] if isinstance(v, list) and len(v) == 1 else (v or None)


SETUP = (":POD1:THReshold 1.65", ":POD2:THReshold 1.65",
         ":CHANnel1:DISPlay 1", ":CHANnel2:DISPlay 1",
         ":CHANnel1:RANGe 8", ":CHANnel1:OFFSet 1.65",
         ":CHANnel2:RANGe 8", ":CHANnel2:OFFSet 1.65",
         ":TIMebase:RANGe 2E-3", ":TRIGger:MODE EDGE", ":TRIGger:SWEep AUTO",
         ":TRIGger:EDGE:LEVel 1.65", ":RUN")


def _scan_gpio(scope, repl, idle):
    """PWM on each GPIO: D lines that toggle, analog channels at PWM_HZ."""
    found, analog = {}, {}
    for g in DRIVABLE:
        _pwm(repl, g)
        time.sleep(0.2)
        hit = sorted(_toggling(scope, 0.4) - set(idle))
        an = {}
        for ch in (1, 2):
            vpp, f = _analog(scope, ch)
            if f and abs(f - PWM_HZ) < 0.05 * PWM_HZ:
                an[f"CH{ch}"] = vpp
        _unpwm(repl, g)
        print(f"GPIO{g:<3d} -> {', '.join(hit + list(an)) or 'nothing'}", flush=True)
        for d in hit:
            found.setdefault(d, []).append(g)
        for c in an:
            analog.setdefault(c, []).append(g)
    return found, analog


def _scan_ext(scope, repl):
    """GPIOs that fire an EXT edge trigger (NORMAL sweep); (gpios, idle hits)."""
    for c in (":TRIGger:EDGE:SOURce EXTernal", ":EXTernal:PROBe 1",
              f":TRIGger:EDGE:LEVel {EXT_LEVEL}", ":TRIGger:SWEep NORMal"):
        scope.command(c)
    ext_idle = _ext_hits(scope, 1.0)
    ext = []
    for g in DRIVABLE:
        _pwm(repl, g)
        time.sleep(0.1)
        hits = _ext_hits(scope)
        _unpwm(repl, g)
        if hits >= 2:
            ext.append(g)
    scope.command(":TRIGger:SWEep AUTO")
    print("EXT:", ext or "nothing", f"(idle hits {ext_idle})")
    return ext, ext_idle


def _measure(scope, repl):
    for c in SETUP:
        scope.command(c)
    repl.exec("from machine import Pin, PWM\n"
              f"for g in {DRIVABLE}: Pin(g, Pin.OUT, value=0)")
    time.sleep(0.5)
    idle = sorted(_toggling(scope, 1.0))
    idle_an = {ch: _analog(scope, ch) for ch in (1, 2)}
    print("idle toggling:", idle or "none", "| CH1/CH2 (Vpp, Hz):", idle_an[1], idle_an[2])
    found, analog = _scan_gpio(scope, repl, idle)
    ext, ext_idle = _scan_ext(scope, repl)
    traffic = _traffic(scope, repl)
    print("UART0 TX:", traffic["tx"], "RX:", traffic["rx"], "flash:", traffic["flash"])
    _clear(scope)
    repl.hard_reset()  # EN pulse (RTS); the board reboots
    busy = set(traffic["tx"] + traffic["rx"] + traffic["flash"])
    en = sorted(_edges(scope)[0] - busy)
    print("during an EN reset:", en or "none")
    return dict(idle=idle, idle_an=idle_an, found=found, analog=analog, ext=ext,
                ext_idle=ext_idle, traffic=traffic, en=en)


def _result(m):
    found, analog, traffic = m["found"], m["analog"], m["traffic"]
    dn = {f"D{i}": _one(found.get(f"D{i}")) for i in range(16)}
    special = {d: "GPIO1 TX0" for d in traffic["tx"]}
    special.update({d: "GPIO3 RX0" for d in traffic["rx"]})
    special.update({d: "flash (GPIO6-11)" for d in traffic["flash"]})
    special.update({d: "EN" for d in m["en"]})
    used = {g for v in list(found.values()) + list(analog.values()) for g in v} | set(m["ext"])
    idle_an = m["idle_an"]
    return {
        "dn_to_gpio": {d: (g if g is not None else special.get(d)) for d, g in dn.items()},
        "ch1": _one(analog.get("CH1")), "ch2": _one(analog.get("CH2")), "ext": _one(m["ext"]),
        "ch1_idle": idle_an[1] if idle_an[1][1] else None,
        "ch2_idle": idle_an[2] if idle_an[2][1] else None,
        "uart_tx": _one(traffic["tx"]), "uart_rx": _one(traffic["rx"]),
        "flash": traffic["flash"], "en": _one(m["en"]),
        "unmapped": [d for d in dn if dn[d] is None and d not in special],
        "unused_gpio": [g for g in DRIVABLE if g not in used],
        "idle_toggling": m["idle"], "ext_idle_hits": m["ext_idle"],
        "mapped": time.strftime("%Y-%m-%d %H:%M"),
    }


def main(port):
    repl = Repl(port)
    with Scope.connect() as scope:
        scope.transport.reset_input()
        orig = scope.state()
        try:
            m = _measure(scope, repl)
        finally:
            print("restore:", scope.restore_state(orig) or "ok")
    repl.close()
    result = _result(m)
    with open(os.path.join(HERE, "pinmap.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    port = sys.argv[1] if len(sys.argv) > 1 else default_port()
    if not port:
        raise SystemExit("no ESP32 board found - give the port or set $ESP_TESTBENCH_PORT")
    main(port)
