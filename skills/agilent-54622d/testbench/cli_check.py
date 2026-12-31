#!/usr/bin/env python3
"""HW check of the CLI paths added 2026-12-06 - runs on either link:

* ``capture --armed-cmd``: the stimulus (a 20 ms pulse from the ESP on the
  analog channel's GPIO) starts only once the scope is armed at 500 ms/div,
  and the pulse is in the record;
* AVERage 16 + ``--points MAXimum``: read as WORD (steps finer than the 8-bit
  LSB), at most 2000 points;
* PEAK: the CSV has ``<src>_min`` / ``<src>_max`` columns;
* ``measure --thresholds``: accepted and read back, a wrong order refused;
* round 3: ``measure --median 5`` on the sine, ``measure -q COUNter`` on the
  square (the counter check lets it through), ``fft --peak`` on a DAC sine.

Needs both analog channels on ESP pins (pinmap.json): the sine goes on the
DAC1 channel, the pulse/square on the other one.  Saves and restores the
scope setup.  Usage::

    python cli_check.py [--esp PORT] [--pinmap FILE] [--out DIR]
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from esp_repl import Repl, default_port  # noqa: E402
from rig import Rig  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, what: str) -> None:
    RESULTS.append((bool(ok), what))
    print(f"{'PASS' if ok else 'FAIL'}  {what}", flush=True)


def cli(*args, timeout=180):
    p = subprocess.run([sys.executable, os.path.join(SKILL, "scope.py"), *args],
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def esp(port: str, code: str) -> str:
    r = Repl(port)
    try:
        r.enter_raw()
        return r.exec(code)
    finally:
        r.close()


def column(path: str, name: str) -> list[tuple[float, float]]:
    with open(path, newline="") as f:
        return [(float(r["time_s"]), float(r[name])) for r in csv.DictReader(f) if r.get(name)]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--esp", default=None, help="ESP32 serial port (default: auto)")
    p.add_argument("--pinmap", default=None)
    p.add_argument("--out", default=None, help="directory for the CSVs (default: a new temp dir)")
    p.add_argument("--pulse", type=int, metavar="GPIO", help=argparse.SUPPRESS)  # the --armed-cmd stimulus
    a = p.parse_args(argv)
    port = a.esp or default_port()
    if a.pulse is not None:
        esp(port, f"from machine import Pin\nimport time\np = Pin({a.pulse}, Pin.OUT)\n"
                  "p.value(1)\ntime.sleep_ms(20)\np.value(0)")
        return 0

    rig = Rig(a.pinmap)
    print(rig.describe())
    chans = [(ch, g, rig.dac(ch)) for ch, g in rig.esp_analog()]
    if len(chans) < 2 or not any(d == 1 for _, _, d in chans):
        print("SKIP: needs both analog channels on ESP pins, one of them on DAC1 (GPIO25)")
        return 0
    sine_ch, _, _ = next(c for c in chans if c[2] == 1)
    pulse_ch, pulse_gpio, _ = next(c for c in chans if c[0] != sine_ch)
    pn, sn = pulse_ch[4:], sine_ch[4:]
    out = a.out or tempfile.mkdtemp(prefix="cli_check_")
    os.makedirs(out, exist_ok=True)
    print(f"pulse/square on {pulse_ch} (GPIO{pulse_gpio}), sine on {sine_ch} (DAC1); files in {out}")

    state = os.path.join(out, "state_before.json")
    rc, msg = cli("state", "save", state)
    if rc:
        print(msg)
        return 2
    try:
        # 1. --armed-cmd at 500 ms/div: armed after ~3 s, the pulse must be caught
        esp(port, "import siggen\nsiggen.stop()\nfrom machine import Pin\n"
                  f"Pin({pulse_gpio}, Pin.OUT, value=0)")
        cli("send", ":TIMebase:MODE MAIN", ":TIMebase:SCALe 500e-3", ":TIMebase:REFerence CENTer",
            f":CHANnel{pn}:DISPlay 1", f":CHANnel{pn}:SCALe 1", f":CHANnel{pn}:OFFSet 1.65",
            ":TRIGger:MODE EDGE", f":TRIGger:EDGE:SOURce CHANnel{pn}", ":TRIGger:EDGE:SLOPe POSitive",
            ":TRIGger:EDGE:LEVel 1.65", ":TRIGger:SWEep NORMal", ":ACQuire:TYPE NORMal")
        cmd = f'"{sys.executable}" "{os.path.abspath(__file__)}" --pulse {pulse_gpio} --esp {port}'
        t0 = time.monotonic()
        rc, msg = cli("capture", pulse_ch, "--armed-cmd", cmd, "--wait", "15",
                      "--out", os.path.join(out, "armed"))
        print(f"   capture --armed-cmd: rc {rc} in {time.monotonic() - t0:.1f} s\n   "
              + msg.replace("\n", "\n   "))
        check(rc == 0 and "armed after" in msg and "exit code 0" in msg,
              "--armed-cmd ran the stimulus once the scope was armed")
        hi = [t for t, v in column(os.path.join(out, "armed.csv"), pulse_ch) if v > 1.65] if rc == 0 else []
        check(bool(hi), f"pulse in the record ({len(hi)} points above 1.65 V)")

        # 2. AVERage 16, MAXimum: WORD (12 bits), at most 2000 points
        # (import every time: opening the port can reset the board, and a fresh
        # REPL has no siggen - seen 2026-12-07 on Linux, at test 2 of 10)
        esp(port, f"import siggen\nsiggen.bench(sine_dac=1, square_pin={pulse_gpio})")
        scale = 0.25
        cli("send", ":TIMebase:SCALe 1e-3", ":TRIGger:SWEep AUTO", f":CHANnel{sn}:DISPlay 1",
            f":CHANnel{sn}:SCALe {scale}", f":CHANnel{sn}:OFFSet 0.86",
            ":ACQuire:TYPE AVERage", ":ACQuire:COUNt 16", ":RUN")
        time.sleep(3)
        cli("send", ":STOP")
        rc, msg = cli("capture", sine_ch, "--points", "MAXimum", "--out", os.path.join(out, "aver"))
        vals = sorted({round(v, 6) for _, v in column(os.path.join(out, "aver.csv"), sine_ch)}) if rc == 0 else []
        steps = [b - x for x, b in zip(vals, vals[1:])]
        lsb8 = 8 * scale / 256
        n = len(column(os.path.join(out, "aver.csv"), sine_ch)) if rc == 0 else 0
        print(f"   AVER 16: rc {rc}, {n} points, {len(vals)} distinct values, smallest step "
              f"{min(steps) if steps else float('nan'):.5f} V (8-bit LSB {lsb8:.5f} V)")
        check(rc == 0 and steps and min(steps) < lsb8 / 2, "averaged record read with 12 bits (WORD)")
        check(rc == 0 and 0 < n <= 2000, "AVER with COUNt > 1 gives at most 2000 points")

        # 3. PEAK: min/max columns
        cli("send", ":ACQuire:TYPE PEAK", ":RUN")
        time.sleep(1)
        rc, msg = cli("capture", pulse_ch, sine_ch, "--single", "--out", os.path.join(out, "peak"))
        head = open(os.path.join(out, "peak.csv")).readline().strip() if rc == 0 else ""
        print(f"   PEAK: rc {rc}, header {head}")
        check(all(f"{c}_{k}" in head for c in (pulse_ch, sine_ch) for k in ("min", "max")),
              "PEAK capture writes <src>_min / <src>_max columns")

        # 4. measure --thresholds
        cli("send", ":ACQuire:TYPE NORMal", ":TIMebase:SCALe 200e-9", ":RUN")
        time.sleep(1)
        rc, msg = cli("measure", pulse_ch, "--thresholds", "PERC,80,50,20", "-q", "RISetime")
        print("   " + msg.replace("\n", "\n   "))
        check(rc == 0 and "thresholds:" in msg and "80" in msg and "20" in msg,
              "measure --thresholds PERC,80,50,20 set and read back")
        rc, msg = cli("measure", pulse_ch, "--thresholds", "PERC,20,50,80")
        check(rc != 0 and "upper > middle > lower" in msg, "wrong threshold order refused")

        # 5. round 3: --median on the sine, COUNter on the square, fft --peak
        cli("send", ":MEASure:DEFine THResholds,STANdard", ":TIMebase:SCALe 2e-3",
            f":CHANnel{sn}:SCALe 0.25", f":CHANnel{sn}:OFFSet 0.86", f":TRIGger:EDGE:SOURce CHANnel{sn}",
            ":TRIGger:EDGE:LEVel 0.86", ":TRIGger:SWEep AUTO", ":RUN")
        time.sleep(1)
        rc, msg = cli("measure", sine_ch, "-q", "VAVerage", "--median", "5")
        print("   " + msg.replace("\n", "\n   "))
        m = re.search(r"VAVerage\s+([-+0-9.eE]+)\s+\(median of 5/5", msg)
        check(rc == 0 and m and 0.75 < float(m.group(1)) < 0.95, "measure --median 5 (sine mean ~0.86 V)")
        rc, msg = cli("measure", pulse_ch, "-q", "COUNter")
        print("   " + msg.replace("\n", "\n   "))
        m = re.search(r"COUNter\s+([-+0-9.eE]+)", msg)
        check(rc == 0 and m and abs(float(m.group(1)) / 1200 - 1) < 0.005 and "note:" not in msg,
              "measure -q COUNter on the 1.2 kHz square, no counter note")
        f_cw = float(esp(port, "import siggen\nprint(siggen.cw(2208, (1,), scale=1, half=-1))"))
        cli("send", ":TIMebase:SCALe 5e-3")
        time.sleep(1)
        rc, msg = cli("fft", sine_ch, "--span", "10000", "--center", "5000", "--peak")
        print("   " + msg.replace("\n", "\n   "))
        m = re.search(r"^peak ([0-9.]+) Hz\s+([-0-9.]+) dBV", msg, re.M)
        check(rc == 0 and m and abs(float(m.group(1)) - f_cw) < 5,
              f"fft --peak finds the {f_cw:.1f} Hz DAC sine")
    finally:
        try:
            esp(port, "import siggen\nsiggen.stop()")
        except Exception as exc:  # noqa: BLE001 - report and go on restoring the scope
            print("esp stop:", exc)
        rc, msg = cli("state", "restore", state)
        print("state restore:", msg)
        rc, msg = cli("errors")
        print("errors:", msg)
    bad = [w for ok, w in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed" + (": FAILED " + "; ".join(bad) if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
