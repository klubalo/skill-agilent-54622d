#!/usr/bin/env python3
"""Hardware test of the analog side and everything not covered by rig_test.py
(~2 min over GPIB, +1 min with --slow).

The ESP32 rig drives the analog channels (siggen.py; which GPIO reaches which
channel comes from pinmap.json via rig.py).  Default ("bench") signals: a clean
140 Hz sine 0.08-1.65 V from a DAC cosine generator (the "sine channel", one
wired to GPIO25 = DAC1 or GPIO26 = DAC2) and a 1.2 kHz 0/3.3 V square with
fast GPIO edges (the "square channel", the other ESP channel).  With two ESP
channels both signals run at once; with one the two take turns on it and MULT
(needs both at once) is skipped.  Phase and XY need both channels on the DACs,
the XY Z axis also GPIO4 on EXT; whatever the wiring cannot do is a SKIP.  Tests
switch to other signals (DC levels, 20/300 kHz sines, a full-scale sine with
real ~300 ns spikes, XY circles, PAL/NTSC sync) and restore the bench.  Every
test checks a behaviour, not just a set/query round trip.  The user's setup,
the status registers, macros, setup slot 2, trace memory PMEM2 and the
calibration label are backed up and restored.

    python scope_test.py [--esp PORT] [--pinmap FILE] [--only status macros ...] [--floppy] [--slow]

--floppy writes a TIFF, CSV and BMP file to the floppy disk (HARDcopy/PRINt);
--slow adds *TST? (about a minute).
"""

from __future__ import annotations

import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from bmp2png import bmp_to_rgb, tiff_bitmap  # noqa: E402
from esp_repl import Repl, default_port  # noqa: E402
from rig import Z_GPIO, Rig, long_name  # noqa: E402
from scope import (Scope, ScopeError, decode_waveform, encode_block,  # noqa: E402
                   scp_unwrap, scp_wrap)

RESULTS = []
ESP = None          # esp_repl.Repl of the signal generator (set in main)
SQ_MID = 1.65       # square threshold (0/3.3 V)
SINE_MID = 0.86     # bench sine centre (0.08-1.65 V)
# Roles from the wiring (set by _roles): sine channel + its siggen DAC, square
# channel + its GPIO; short ("CHAN2") and long ("CHANnel2") channel names.
RIG = None
SC = SN = SINE_DAC = None
QC = QN = SQ_GPIO = None
SHARED = False      # sine and square share one channel: one at a time
DUAL = False        # both analog channels on DACs (XY, phase)
CURRENT = None      # signal now running: "bench" (both), "sine", "square", "custom"


def _roles(rig):
    global RIG, SC, SN, SINE_DAC, QC, QN, SQ_GPIO, SHARED, DUAL
    RIG = rig
    analog = rig.esp_analog()
    if not analog:
        raise SystemExit("scope_test needs an analog channel driven by the ESP "
                         f"(ch1/ch2 in {rig.path}) - see map_pins.py")
    # sine on DAC1 first: only DAC1's full-scale cosine spikes reliably (the
    # glitch test needs it; DAC2 fired 0-1 of 5 windows, 2026-12-06)
    dacs = sorted(((ch, rig.dac(ch)) for ch, _ in analog if rig.dac(ch)), key=lambda cd: cd[1])
    if dacs:
        SC, SINE_DAC = dacs[0]
        SN = long_name(SC)
    rest = [(ch, g) for ch, g in analog if ch != SC]
    QC, SQ_GPIO = rest[0] if rest else analog[0]
    QN = long_name(QC)
    SHARED = QC == SC
    DUAL = len(dacs) == 2


def esp(code):
    return ESP.exec(code).strip()


def custom(code):
    """Run a signal other than the bench (bench()/need() restore it)."""
    global CURRENT
    CURRENT = "custom"
    return esp(code)


def bench(kind=None):
    """(Re)start the default signals: sine + square on their channels, or on a
    shared channel ``kind`` ("square" when not given, or "sine")."""
    global CURRENT
    if not SHARED:
        dac = SINE_DAC if SINE_DAC else None
        CURRENT = "bench"
        return float(esp(f"print(siggen.bench(sine_dac={dac}, square_pin={SQ_GPIO}))"))
    kind = kind or "square"
    CURRENT = kind
    if kind == "sine":
        return float(esp(f"print(siggen.bench(sine_dac={SINE_DAC}, square_pin=None))"))
    return float(esp(f"print(siggen.bench(sine_dac=None, square_pin={SQ_GPIO}))"))


def need(kind):
    """Make sure the bench ``kind`` signal ("sine"/"square") is running."""
    if CURRENT not in ("bench", kind):
        bench(kind)


def no_sine(name):
    """True (and a SKIP) when no channel has a DAC for the sine checks."""
    if SC is None:
        skip(name, "no analog channel on a DAC (GPIO25/26) in the wiring")
    return SC is None


def report(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {name:40s} {detail}")


def skip(name, why):
    """A check the current wiring cannot run (not counted)."""
    print(f"SKIP  {name:40s} {why}")


def fires(s, wait=3.0):
    try:
        s.acquire_single(timeout=wait)
        return True
    except ScopeError:
        return False


def num(s, q):
    return float(s.query(q))


def measure_retry(s, quantity, source, tries=3):
    """A single measurement may come back invalid (9.9E37) right after a setup change."""
    for _ in range(tries):
        v = s.measure(quantity, source)
        if v is not None:
            return v
        time.sleep(0.5)
    return None


def measure_median(s, quantity, source, n=7, gap=0.3):
    """Median over ``n`` reads of a running scope (fresh records).  VAVerage and
    VRMS of the bench sine come back computed over a wrong interval in 1-13 %
    of the records (0.48 instead of 0.86 V; the record's data are fine and a
    re-query of the same stopped record repeats the wrong value) - 2026-12-06."""
    vals = []
    for _ in range(n):
        v = s.measure(quantity, source)
        if v is not None:
            vals.append(v)
        time.sleep(gap)
    return sorted(vals)[len(vals) // 2] if vals else None


def ns(v):
    return "n/a" if v is None else f"{v * 1e9:.1f}"


def no_errors(s):
    e = s.errors()
    return not e, e


def base_setup(s, tscale=200e-6, kind="square"):
    """Bench sine + square on screen (on a shared channel only ``kind``; starts
    it if needed - set custom signals after this), edge trigger on the square
    (or on the shared channel's sine), AUTO sweep."""
    need(kind)
    cmds = [":TIMebase:MODE MAIN", f":TIMebase:SCALe {tscale}", ":TIMebase:POSition 0",
            ":TIMebase:REFerence CENTer", ":CHANnel1:DISPlay 1", ":CHANnel2:DISPlay 1"]
    if not SHARED or kind == "square":
        cmds += [f":{QN}:SCALe 1", f":{QN}:OFFSet {SQ_MID}"]
    if SC and (not SHARED or kind == "sine"):
        cmds += [f":{SN}:SCALe 0.25", f":{SN}:OFFSet {SINE_MID}"]
    for c in cmds + [":ACQuire:TYPE NORMal", ":FUNCtion:DISPlay 0", ":POD1:DISPlay 0", ":POD2:DISPlay 0"]:
        s.command(c)
    if SHARED and kind == "sine":
        s.trigger_edge(SC, "POS", level=SINE_MID, sweep="AUTO")
    else:
        s.trigger_edge(QC, "POS", level=SQ_MID, sweep="AUTO")
    s.run()
    time.sleep(0.5)


def vt0(s, wait=1.5):
    """Sine channel voltage at the trigger point of one fresh acquisition (None = no trigger)."""
    if not fires(s, wait):
        return None
    return num(s, f":MEASure:VTIMe? 0,{SC}")


# --------------------------------------------------------------------------- tests

def t_status(s):
    regs = {q: s.query(q) for q in ("*ESE?", "*SRE?", ":OPEE?")}
    try:
        s.cls()
        s.command("*ESE 255")
        s.command(":NO:SUCH:COMMAND")
        time.sleep(0.2)
        stb = int(s.query("*STB?"))
        esr = int(s.query("*ESR?"))
        report("*ESR CME bit after a bad command", esr & 32, f"ESR={esr}")
        report("*STB ESB bit (ESR & ESE != 0)", stb & 32, f"STB={stb}")
        s.errors()
        s.command("*OPC")
        report("*OPC sets ESR bit 0", int(s.query("*ESR?")) & 1)
        s.command("*SRE 32")
        s.command(":OPEE 8")
        report("*SRE / :OPEE set + query", int(s.query("*SRE?")) == 32 and int(s.query(":OPEE?")) == 8)
        # :AER? latches the "trigger armed" event and clears on read
        base_setup(s)
        s.stop()
        s.query(":AER?")
        s.trigger_edge(QC, "POS", level=4.5, sweep="NORMal")  # above the 3.3 V square: never fires
        s.single()
        time.sleep(0.3)
        report(":AER? latches the arm event, read clears", int(s.query(":AER?")) == 1
               and int(s.query(":AER?")) == 0)
        s.command("*WAI")
        report("*WAI accepted", no_errors(s)[0])
        s.stop()
        s.trigger_edge(QC, "POS", level=SQ_MID, sweep="AUTO")
        time.sleep(0.3)
        s.query(":TER?")
        s.command("*TRG")  # reference says "= :RUN"; FW A.02.31 does ONE acquisition
        time.sleep(0.5)
        report("*TRG = one acquisition, scope stays stopped", int(s.query(":TER?")) == 1
               and not s.is_running())
    finally:
        for q, v in regs.items():
            s.command(f"{q[:-1]} {v}")


def t_macros(s):
    existing = s.query("*LMC?").strip().strip('"')
    backup = {}
    for label in [x.strip().strip('"') for x in existing.split(",") if x.strip().strip('"')]:
        backup[label] = s.queryblock(f'*GMC? "{label}"')
    try:
        body = b":CHANnel1:SCALe 0.2"
        s.transport.write(b'*DMC "CLTEST",' + encode_block(body))
        report("*DMC define + *LMC? lists it", "CLTEST" in s.query("*LMC?").upper())
        report("*GMC? returns the definition", s.queryblock('*GMC? "CLTEST"') == body)
        s.command("*EMC 1")
        s.command(":CHANnel1:SCALe 0.05")
        s.command("CLTEST")
        report("macro expands (*EMC 1)", abs(num(s, ":CHANnel1:SCALe?") - 0.2) < 1e-9)
        s.command("*EMC 0")
        s.command("CLTEST")
        err = s.errors()
        report("macro disabled (*EMC 0) -> undefined header", any(c == -113 for c, _ in err), str(err))
        s.command("*EMC 1")
        s.command("*PMC")
        report("*PMC purges macros", s.query("*LMC?").strip().strip('"') == "")
    finally:
        for label, body in backup.items():
            s.transport.write(f'*DMC "{label}",'.encode() + encode_block(body))


def t_setup(s):
    pre = s.state()
    # Put a known non-default value in so "*RST changes the setup" is meaningful
    # even when the scope was already at its power-on defaults (e.g. --only setup
    # on a freshly reset scope).  The pre-test state is restored at the end so
    # the forced range does not leak into the following tests.
    s.command(":CHANnel1:RANGe 5")
    orig = s.state()
    s.reset()
    s.sync()
    report("*RST changes the setup", s.state()["settings"] != orig["settings"])
    errs = s.restore_state(orig)
    now = s.state()["settings"]
    diff = [k for k in orig["settings"] if orig["settings"][k] != now.get(k)]
    # ":MEASure:SOURce?" returns "<source1>,<source2>|NONE"; NONE is a
    # return-only value (setting it gives -241), so a setup saved while the
    # front panel had a single-source measurement (source2=NONE) cannot be
    # restored exactly - the scope keeps a real channel in source2, and the
    # replay of the one-source form can post -221 Settings conflict.  That one
    # field (and its -221) is the only accepted deviation.
    sour_none = (":MEASure?" in diff
                 and orig["settings"][":MEASure?"].endswith(",NONE"))
    real = [k for k in diff if not (sour_none and k == ":MEASure?")]
    real_errs = [e for e in errs
                 if not (sour_none and e[0] == -221 and "onflict" in e[1])]
    report("state restore after *RST is exact", not real and not real_errs,
           f"{real_errs or ''} differs: {[(k, orig['settings'][k][:60], now.get(k, '')[:60]) for k in real]}"
           if real or real_errs else str(errs or ""))

    need("square")
    s.autoscale()
    time.sleep(3)
    s.sync(timeout=30)
    f = s.measure("FREQuency", QC)
    report(":AUToscale finds the 1.2 kHz square", f and 1150 < f < 1250, f"{f} Hz")
    s.restore_state(orig)

    blk = s.queryblock(":SYSTem:SETup?")
    s.transport.write(b":SYSTem:SETup " + encode_block(blk))
    s.sync()
    ok, e = no_errors(s)
    report(":SYSTem:SETup? / :SYSTem:SETup round trip", ok and len(blk) > 1000, f"{len(blk)} B {e or ''}")

    # .SCP file (IntuiLink / floppy format) around the learn string
    tb = num(s, ":TIMebase:SCALe?")
    f = scp_wrap(s.learn(), s.idn(), "scope_test")
    s.command(":TIMebase:SCALe 0.001")
    info, data = scp_unwrap(f)
    s.restore(data)
    s.sync()
    ok, e = no_errors(s)
    report(".SCP save + restore", ok and info["model"] in s.idn()
           and abs(num(s, ":TIMebase:SCALe?") - tb) < 1e-12, f"{len(f)} B {e or ''}")

    # setup slot 2: back up, test *SAV/*RCL, put the original back.  *SAV n
    # also overwrites trace memory PMEMn with the current display (INTERN_n
    # holds both; measured 2026-12-06), so PMEM2 is backed up and put back too
    # - before that, every run left a screenshot of the test in PMEM2.
    trace2 = s.read_trace(2)
    if trace2:
        _backup_file("PMEM2_pre_SAV.tif", trace2)
    s.command("*RCL 2")
    s.sync()
    slot_tb = num(s, ":TIMebase:SCALe?")
    slot = s.learn()
    _backup_file("slot2.lrn", slot)
    try:
        s.command(":TIMebase:SCALe 0.002")
        s.command("*SAV 2")
        s.command(":TIMebase:SCALe 0.0005")
        s.command("*RCL 2")
        s.sync()
        report("*SAV 2 / *RCL 2", abs(num(s, ":TIMebase:SCALe?") - 0.002) < 1e-12)
    finally:
        s.restore(slot)
        s.sync()
        s.command("*SAV 2")
        s.command("*RCL 2")
        s.sync()
        report("slot 2 restored from backup", abs(num(s, ":TIMebase:SCALe?") - slot_tb) < 1e-12,
               f"{slot_tb} s/div")
        if trace2:
            import pmem
            s.write_trace(2, trace2)
            back = s.read_trace(2)
            report("PMEM2 put back after *SAV 2 (pixel-identical)",
                   back is not None
                   and pmem.decode_native(back)[2] == pmem.decode_native(trace2)[2],
                   f"{len(trace2)} B")
        else:
            skip("PMEM2 put back after *SAV 2", "PMEM2 was empty - *SAV 2 filled "
                 "it and a memory cannot be made empty again")
        s.restore_state(orig)

    s.trigger_edge(QC, "POS", level=SQ_MID, sweep="AUTO")
    s.digitize(QC, timeout=10)
    report(":DIGitize completes and stops", not s.is_running())
    s.restore_state(pre)


def _backup_file(name, data):
    d = os.path.join(HERE, "backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, time.strftime("%Y%m%d_%H%M%S_") + name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def t_trace_memory(s):
    from bmp2png import tiff_bitmap
    src = s.query(":DISPlay:SOURce?")
    backup = s.read_trace(2)
    path = _backup_file("PMEM2.tif", backup) if backup else None
    try:
        base_setup(s)
        s.merge_trace(2)
        merged = s.read_trace(2)
        report(":MERGe stores the display in PMEM2", merged and merged != backup
               and tiff_bitmap(merged)[3] != (backup and tiff_bitmap(backup)[3]),
               f"{len(backup or b'')} -> {len(merged or b'')} B TIFF")
        s.command(":VIEW PMEMory2")
        report(":VIEW PMEMory2 (show the trace)", no_errors(s)[0])
        s.command(":CDISplay")
        s.command(":DISPlay:CLEar")
        report(":CDISplay / :DISPlay:CLEar", no_errors(s)[0])
    finally:
        if backup:
            # A backup whose image strip is shorter than 1024*256/8 decodes
            # short (a truncated TIFF, e.g. left by an interrupted restore):
            # comparing against it would pass vacuously.
            bw, bh, bb, braw = tiff_bitmap(backup)
            if len(braw) != 1024 * 256 // 8:
                skip("PMEM2 restored (pixel-identical)",
                     f"backup {path} is a truncated TIFF (decodes {len(braw)} "
                     f"of 32768 px); not a valid restore reference")
            else:
                try:
                    s.write_trace(2, backup)
                except ScopeError as exc:
                    skip("PMEM2 restored (pixel-identical)",
                         f"backup {len(backup)} B could not be restored - {exc}")
                else:
                    again = s.read_trace(2)
                    import pmem
                    route = (f"direct ({len(backup)} B TIFF)"
                             if s._direct_tiff(backup) is not None else
                             f"chunks+':MERGe' ({len(backup)} B, "
                             f"{len(pmem.chunk_rows(braw))} chunks)")
                    report("PMEM2 restored (pixel-identical)",
                           again and tiff_bitmap(again)[3] == braw,
                           f"{route}, backup {os.path.basename(path)}")
        s.command(f":DISPlay:SOURce {src}")


def t_display(s):
    s.command(":BLANk CHANnel1")
    off = s.query(":STATus? CHANnel1")
    try:  # the guard asks :STATus? first - reading a blanked channel would hang
        s.capture("CHAN1")
        refused = ""
    except ScopeError as exc:
        refused = str(exc)
    s.command(":VIEW CHANnel1")
    on = s.query(":STATus? CHANnel1")
    report(":BLANk / :VIEW / :STATus?", off.strip() in ("0", "+0") and on.strip() in ("1", "+1"), f"{off}/{on}")
    report("capture refuses a blanked channel", "not displayed" in refused, refused)
    t0 = time.monotonic()
    img = s.screen_image("TIFF")
    w, h, bps, raw = tiff_bitmap(img)
    report(":DISPlay:DATA? TIFF,SCReen",
           (w, h, bps) == (512, 349, 8) and len(raw) == w * h,
           f"{len(img)} B, {w}x{h}x{bps}, {time.monotonic() - t0:.1f} s")
    # default = the faster format of the link: BMP over GPIB, TIFF on RS-232
    gpib = getattr(s.transport, "handshake", "") == "GPIB"
    t0 = time.monotonic()
    img = s.screen_image()
    size = bmp_to_rgb(img)[:2] if img[:2] == b"BM" else tiff_bitmap(img)[:2]
    report(f"default screenshot = {'BMP (GPIB)' if gpib else 'TIFF'}",
           (img[:2] == b"BM") == gpib and size == (512, 349),
           f"{len(img)} B, {size[0]}x{size[1]}, {time.monotonic() - t0:.1f} s")
    s.command(":DISPlay:VECTors 0")
    v0 = s.query(":DISPlay:VECTors?")
    s.command(":DISPlay:VECTors 1")
    s.command(":DISPlay:PERSistence INFinite")
    p = s.query(":DISPlay:PERSistence?")
    s.command(":DISPlay:PERSistence MINimum")
    report(":DISPlay:VECTors / :PERSistence", v0.strip() in ("0", "+0") and p.startswith("INF"))
    lab = s.queryblock(":DISPlay:LABList?", binary=False)
    report(":DISPlay:LABList? (label list block)", len(lab) > 10, f"{len(lab)} B")
    s.command(":DIGital0:POSition 5")
    report(":DIGital0:POSition", int(float(s.query(":DIGital0:POSition?"))) == 5)
    s.command(":DIGital0:THReshold 2.0")
    report(":DIGital0:THReshold sets the D0-D7 group",
           abs(num(s, ":POD1:THReshold?") - 2.0) < 1e-6 and abs(num(s, ":DIGital3:THReshold?") - 2.0) < 1e-6)


def _peak_pairs(v):
    """Fraction of adjacent sample pairs containing both a high and a low level."""
    mid = (max(v) + min(v)) / 2
    pairs = [(v[i], v[i + 1]) for i in range(0, len(v) - 1, 2)]
    return sum(1 for a, b in pairs if (a > mid) != (b > mid)) / len(pairs)


def _sample_noise(v):
    """Sample-to-sample noise of one record: rms of the second difference / sqrt(6)
    (white noise); anything smooth (drift, low-frequency signal) cancels."""
    d = [v[i + 1] - 2 * v[i] + v[i - 1] for i in range(1, len(v) - 1)
         if None not in (v[i - 1], v[i], v[i + 1])]
    return math.sqrt(sum(x * x for x in d) / len(d) / 6)


def t_acquire(s):
    # Noise of a DC level from DAC1 at 10 mV/div, triggered from the mains (LINE).
    # A DAC sine is no good: its 8-bit staircase is in every record and does not
    # average out.  WORD keeps the averaged record's extra resolution.
    if not no_sine("AVERage 64 lowers the noise"):
        base_setup(s, 5e-3, "sine")
        custom(f"siggen.dac({SINE_DAC}, 128)")
        s.command(f":{SN}:SCALe 0.01")
        s.command(f":{SN}:OFFSet 1.64")
        s.trigger_edge("LINE", "POS", sweep="NORMal")
        s.acquire_single()
        n_norm = _sample_noise(s.capture(SC, fmt="WORD", check=False)[1])
        s.command(":ACQuire:TYPE AVERage")
        s.command(":ACQuire:COUNt 64")
        s.run()
        time.sleep(5)  # 64 sweeps of 50 ms + re-arm
        s.stop()
        n_avg = _sample_noise(s.capture(SC, fmt="WORD", check=False)[1])
        bench()
        report("AVERage 64 lowers the noise (DAC DC level, LINE trigger)", n_avg < 0.25 * n_norm,
               f"sample noise {n_norm * 1e3:.2f} -> {n_avg * 1e3:.3f} mV rms")
    else:
        s.command(":ACQuire:TYPE AVERage")
        s.command(":ACQuire:COUNt 64")
    s.command(":ACQuire:COMPlete 100")
    report(":ACQuire:COMPlete / :COUNt", int(float(s.query(":ACQuire:COMPlete?"))) == 100
           and int(float(s.query(":ACQuire:COUNt?"))) == 64)
    s.command(":ACQuire:TYPE NORMal")

    # sample rate / acquired points (read-only): 100 MSa/s with both channels,
    # 200 MSa/s interleaved with one; points = rate x 10 div x s/div until the
    # memory (1 M points per channel, 2 M interleaved) makes the rate drop.
    # A stopped scope keeps reporting its last record (6.25 MSa/s after 5 ms/div).
    s.run()
    rates = {}
    for nch in (2, 1):
        s.command(f":CHANnel2:DISPlay {1 if nch == 2 else 0}")
        for tb in (100e-6, 10e-3, 200e-3):
            s.command(f":TIMebase:SCALe {tb}")
            time.sleep(0.6)
            rates[(nch, tb)] = (num(s, ":ACQuire:SRATe?"), int(float(s.query(":ACQuire:POINts?"))))
    s.command(":CHANnel2:DISPlay 1")
    ok = all(abs(sr * 10 * tb - pts) <= 0.01 * pts for (_, tb), (sr, pts) in rates.items())
    ok = ok and rates[(2, 100e-6)][0] == 1e8 and rates[(1, 100e-6)][0] == 2e8
    ok = ok and rates[(2, 200e-3)][1] == 1_000_000 and rates[(1, 200e-3)][1] == 2_000_000
    ok = ok and rates[(2, 200e-3)][0] < rates[(2, 10e-3)][0] < rates[(2, 100e-6)][0]
    report(":ACQuire:SRATe? / :POINts? follow timebase and channel count", ok,
           "; ".join(f"{n}ch {tb:g} s/div {sr:.3g} Sa/s {p} pts" for (n, tb), (sr, p) in rates.items()))

    base_setup(s, 200e-3)  # 2 ms buckets >> 0.83 ms period of the square
    s.command(":ACQuire:TYPE NORMal")
    s.acquire_single(timeout=10)
    _, vn, _ = s.capture(QC, check=False)
    s.command(":ACQuire:TYPE PEAK")
    s.acquire_single(timeout=10)
    _, vp, _ = s.capture(QC, check=False)
    fn, fp = _peak_pairs([x for x in vn if x is not None]), _peak_pairs([x for x in vp if x is not None])
    report("PEAK detect keeps min+max of every bucket", fp > 0.9 and fp > fn + 0.2,
           f"pairs with both levels: NORMal {fn:.2f}, PEAK {fp:.2f}")
    s.command(":ACQuire:TYPE NORMal")

    base_setup(s, 5e-9)
    s.trigger_edge(QC, "POS", level=SQ_MID, sweep="NORMal")
    res = {}
    for mode in ("RTIMe", "ETIMe"):
        s.command(f":ACQuire:MODE {mode}")
        s.run()
        time.sleep(1.5)
        s.stop()
        _, v, _ = s.capture(QC, check=False)
        changes = sum(1 for i in range(1, len(v)) if None not in (v[i], v[i - 1]) and v[i] != v[i - 1])
        # measure on fresh acquisitions: a stopped RTIMe record without a
        # measurable edge stays 9.9E+37 however often it is asked, and querying
        # while ETIMe fills its record interrupts the fill (fewer points)
        s.run()
        time.sleep(1.5)
        res[mode] = (changes, measure_retry(s, "RISetime", QC))
        s.stop()
    s.command(":ACQuire:MODE ETIMe")
    (cr, rr), (ce, re_) = res["RTIMe"], res["ETIMe"]
    report("ETIMe fills 5 ns/div, RTIMe interpolates 100 MSa/s", ce > 2 * cr and rr and re_ and re_ < rr,
           f"value changes {cr} vs {ce}, rise {ns(rr)} vs {ns(re_)} ns")


def t_channel(s):
    base_setup(s, 20e-9)
    s.trigger_edge(QC, "POS", level=SQ_MID, sweep="NORMal")
    s.run()
    time.sleep(1)
    r0 = measure_retry(s, "RISetime", QC)
    s.command(f":{QN}:BWLimit 1")
    time.sleep(1.5)
    r1 = measure_retry(s, "RISetime", QC)
    s.command(f":{QN}:BWLimit 0")
    report(":CHANnel:BWLimit slows the edge", r0 and r1 and r1 > r0 + 3e-9,
           f"rise {ns(r0)} -> {ns(r1)} ns")
    base_setup(s)
    vav = s.measure("VAVerage", QC)
    s.command(f":{QN}:INVert 1")
    s.command(f":{QN}:OFFSet {-SQ_MID}")  # the inverted trace would leave the screen
    time.sleep(1)
    vinv = s.measure("VAVerage", QC)
    s.command(f":{QN}:INVert 0")
    s.command(f":{QN}:OFFSet {SQ_MID}")
    report(":CHANnel:INVert", vav and vinv and abs(vav + vinv) < 0.1 * abs(vav), f"{vav} -> {vinv} V")
    probe = s.query(f":{QN}:PROBe?")
    s.command(f":{QN}:PROBe 1")
    err = s.errors()
    report(":CHANnel:PROBe locked by the sensed AutoProbe", err and float(s.query(f":{QN}:PROBe?")) == float(probe),
           f"{probe} kept, {err}")
    s.command(f":{QN}:UNITs AMPeres")
    u = s.query(f":{QN}:UNITs?")
    s.command(f":{QN}:UNITs VOLTs")
    report(":CHANnel:UNITs AMPeres / VOLTs", u.startswith("AMP") and s.query(f":{QN}:UNITs?").startswith("VOLT"), u)
    s.command(":CHANnel1:IMPedance ONEMeg")
    report(":CHANnel:IMPedance ONEMeg (only option here)", no_errors(s)[0])

    # input coupling on the bench sine 0.08-1.65 V: AC drops the 0.86 V mean
    # (3.5 Hz high-pass, the 140 Hz sine passes), GND flattens the trace
    if no_sine(":CHANnel:COUPling DC / AC / GND"):
        return
    base_setup(s, 2e-3, "sine")
    got = {}
    for coup, off in (("DC", SINE_MID), ("AC", 0.0), ("GND", 0.0)):
        s.command(f":{SN}:COUPling {coup}")
        s.command(f":{SN}:OFFSet {off}")
        s.trigger_edge(SC, "POS", level=off, sweep="AUTO")
        time.sleep(3 if coup == "AC" else 1.5)  # let the AC coupling capacitor settle
        # median: a single VAVerage may be computed over a wrong interval
        # (measure_median); the trigger source does not matter
        got[coup] = (measure_median(s, "VAVerage", SC), measure_retry(s, "VPP", SC),
                     s.query(f":{SN}:COUPling?"))
    s.command(f":{SN}:COUPling DC")
    s.command(f":{SN}:OFFSet {SINE_MID}")
    s.command(f":{SN}:RANGe 4")  # full screen = 8 divisions
    sc8 = num(s, f":{SN}:SCALe?")
    s.command(f":{SN}:SCALe 0.25")
    report(":CHANnel:RANGe = 8 x SCALe", abs(sc8 - 0.5) < 1e-6 and abs(num(s, f":{SN}:RANGe?") - 2.0) < 1e-6,
           f"RANGe 4 -> SCALe {sc8}")
    (dca, dcp, _), (aca, acp, acq), (gna, gnp, gnq) = got["DC"], got["AC"], got["GND"]
    report(":CHANnel:COUPling DC / AC / GND", dca and abs(dca - 0.86) < 0.1 and aca is not None
           and abs(aca) < 0.05 and acp and abs(acp - dcp) < 0.1 * dcp and gnp is not None and gnp < 0.1
           and acq == "AC" and gnq == "GND",
           " ".join(f"{k}: avg {v[0]}, Vpp {v[1]}" for k, v in got.items()))


def t_math(s):
    base_setup(s, 200e-6)
    ops = ["DIFF", "INTegrate"]  # "DIFFerentiate" exceeds 12 chars (-112)
    if SHARED or SC is None:
        skip("FUNC MULT tracks CH1*CH2", "needs the sine and the square on separate channels")
    else:
        ops.append("MULTiply")
    res = {}
    for op in ops:
        s.command(f":FUNCtion:OPERation {op}")
        if op != "MULTiply":
            s.command(f":FUNCtion:SOURce {QN}")
        s.command(":FUNCtion:DISPlay 1")
        time.sleep(1)
        res[op] = (s.query(":FUNCtion:RANGe?"), s.query(":FUNCtion:OFFSet?"))
        if op == "DIFF":
            s.command(":FUNCtion:RANGe 4e7")  # V/s: 5 V edges on a 50 ns grid; auto range is tiny
            s.command(":FUNCtion:OFFSet 0")
        s.acquire_single()
        t, f, _ = s.capture("FUNCtion", check=False)
        _, sq, _ = s.capture(QC, check=False)
        other = s.capture(SC, check=False)[1] if op == "MULTiply" else sq
        pts = [(ti, fi, a, b) for ti, fi, a, b in zip(t, f, other, sq) if None not in (fi, a, b)]
        if op == "DIFF":
            mid = SQ_MID
            edges = {i for i in range(1, len(pts)) if (pts[i][3] > mid) != (pts[i - 1][3] > mid)}
            top = sorted(range(len(pts)), key=lambda i: -abs(pts[i][1]))[:max(3, len(edges))]
            hit = sum(1 for i in top if any(abs(i - e) <= 3 for e in edges)) / len(top)
            report(f"FUNC DIFF peaks sit on the {QC} edges", hit > 0.8, f"{hit:.0%} of top values")
        elif op == "INTegrate":
            hi = [pts[i + 1][1] - pts[i][1] for i in range(len(pts) - 1) if pts[i][3] > SQ_MID]
            lo = [pts[i + 1][1] - pts[i][1] for i in range(len(pts) - 1) if pts[i][3] < SQ_MID]
            sh, sl = sum(hi) / len(hi), sum(lo) / len(lo)
            report(f"FUNC INT rises faster while {QC} is high", sh > sl and sh > 0,
                   f"slope high {sh:.3g}, low {sl:.3g} per sample")
        else:  # MULT is always CH1 x CH2: sine x square in either order
            prod = [a * b for _, _, a, b in pts]
            fv = [fi for _, fi, _, _ in pts]
            mp, mf = sum(prod) / len(prod), sum(fv) / len(fv)
            cov = sum((p - mp) * (q - mf) for p, q in zip(prod, fv))
            sp = math.sqrt(sum((p - mp) ** 2 for p in prod))
            sf = math.sqrt(sum((q - mf) ** 2 for q in fv))
            corr = cov / (sp * sf) if sp and sf else 0
            report("FUNC MULT tracks CH1*CH2", corr > 0.8, f"correlation {corr:.2f}")
    # twice the auto scale of the last operation: the legal range depends on it
    # (INTegrate here takes <= 0.1 V*s/div, SCALe 2 -> -222; MULT took 2)
    want = float(res[ops[-1]][0]) / 4
    s.command(f":FUNCtion:SCALe {want:g}")
    s.command(":FUNCtion:REFerence 0")
    report(":FUNCtion:SCALe / :REFerence", abs(num(s, ":FUNCtion:SCALe?") / want - 1) < 1e-3
           and no_errors(s)[0], f"SCALe {want:g} on {ops[-1]}; auto ranges {res}")
    s.command(":FUNCtion:DISPlay 0")

    # scope FFT on a clean DAC sine: the peak sits on the generator frequency
    if no_sine("scope FFT peak = DAC sine frequency"):
        return
    base_setup(s, 5e-3, "sine")  # 50 ms record -> 20 Hz resolution
    f_cw = float(custom(f"print(siggen.cw(2070, ({SINE_DAC},), scale=1, half=-1))"))
    s.trigger_edge(SC, "POS", level=SINE_MID, sweep="AUTO")
    freqs, dbv, _ = s.fft(SC, span=10e3, center=5e3)
    bench()
    pk = max(range(len(dbv)), key=lambda i: dbv[i])
    report("scope FFT peak = DAC sine frequency", abs(freqs[pk] - f_cw) < 50,
           f"{freqs[pk]:.0f} Hz ({dbv[pk]:.1f} dBV) vs generator {f_cw:.0f} Hz")


def t_power(s):
    """Power / energy recipe: DC levels on both DACs, CH2 in amperes, MULT =
    V x I, INT of MULT = energy, zero at the screen centre (2026-12-06)."""
    if not DUAL:
        skip("power: MULT = V x I, INT of MULT = energy", "needs both analog channels on the DACs")
        return
    base_setup(s, 1e-3)
    d1, d2 = RIG.dac("CHAN1"), RIG.dac("CHAN2")
    custom(f"siggen.stop(); siggen.dac({d1}, 120); siggen.dac({d2}, 60)")
    for c in (":CHANnel1:SCALe 0.5", ":CHANnel1:OFFSet 1.5", ":CHANnel2:SCALe 0.5",
              ":CHANnel2:OFFSet 1.5", ":CHANnel2:UNITs AMPeres"):
        s.command(c)
    s.trigger_edge("CHAN1", "POS", level=1.0, sweep="AUTO")
    try:
        time.sleep(1.5)
        units = s.query(":CHANnel2:UNITs?").strip()
        v1, i2 = measure_retry(s, "VAVerage", "CHAN1"), measure_retry(s, "VAVerage", "CHAN2")
        s.command(":FUNCtion:OPERation MULTiply")
        s.command(":FUNCtion:DISPlay 1")
        time.sleep(1.5)
        p = measure_retry(s, "VAVerage", "FUNCtion")
        report(":CHANnel2:UNITs AMPeres + FUNC MULT average = V x I", units == "AMP" and v1 and i2
               and p and abs(p / (v1 * i2) - 1) < 0.02,
               f"units {units}, {v1} V x {i2} A = {v1 and i2 and v1 * i2:.4g}, MULT {p} W")
        s.command(":FUNCtion:OPERation INTegrate")
        s.command(":FUNCtion:SOURce MULTiply")
        time.sleep(1.5)

        def vt(t):
            return float(s.query(f":MEASure:VTIMe? {t},FUNCtion"))
        src = s.query(":FUNCtion:SOURce?").strip()
        e = vt(2.5e-3) - vt(-2.5e-3)
        report(":FUNCtion:SOURce MULT + INT: energy over 5 ms = P x 5 ms", src == "MULT" and p
               and abs(e / (p * 5e-3) - 1) < 0.03, f"source {src}, {e:.4g} J vs {p and p * 5e-3:.4g} J")
        s.command(":TIMebase:POSition 2e-3")   # trigger 2 ms left of the centre
        time.sleep(1.5)
        z, at0 = vt(2e-3), vt(0)
        report("INT is zero at the screen centre (not at the trigger)", p and abs(z) < 0.02 * p * 5e-3
               and abs(at0 / (-p * 2e-3) - 1) < 0.05, f"VTIMe(centre 2 ms) {z:.3g}, VTIMe(trigger) {at0:.4g} J")
    finally:
        for c in (":CHANnel2:UNITs VOLTs", ":FUNCtion:DISPlay 0", ":TIMebase:POSition 0"):
            s.command(c)
        bench()


def t_zoom(s):
    """Measurements in the zoom window (:TIM:MODE WIND): voltage extremes from
    the window, averages/frequency fall back to the main record without a full
    period in it (2026-12-06)."""
    if no_sine("zoom: VMIN/VMAX inside the window, VAV/FREQ fall back"):
        return
    base_setup(s, 1e-3, "sine")
    f_cw = float(custom(f"print(siggen.cw(552, ({SINE_DAC},), scale=1, half=-1))"))
    s.trigger_edge(SC, "POS", level=SINE_MID, sweep="AUTO")
    try:
        time.sleep(1.5)
        quant = ("VMIN", "VMAX", "VAVerage", "FREQuency")
        main = {q: measure_retry(s, q, SC) for q in quant}
        s.command(":TIMebase:WINDow:SCALe 20e-6")          # 200 us around the sine peak
        s.command(f":TIMebase:WINDow:POSition {0.25 / f_cw}")
        s.command(":TIMebase:MODE WINDow")
        time.sleep(1.5)
        win = {q: measure_retry(s, q, SC) for q in quant}
        ok = all(main.values()) and all(win.values())
        vpp = ok and main["VMAX"] - main["VMIN"]
        report("zoom window: VMIN measured inside the window", ok and win["VMIN"] > main["VMIN"] + 0.7 * vpp,
               f"window {win['VMIN']} V, main {main['VMIN']} V")
        report("zoom window: VAV / FREQ fall back to the main record", ok
               and abs(win["VAVerage"] / main["VAVerage"] - 1) < 0.03
               and abs(win["FREQuency"] / main["FREQuency"] - 1) < 0.01,
               f"VAV {win['VAVerage']} vs {main['VAVerage']}, FREQ {win['FREQuency']} vs {main['FREQuency']}")
    finally:
        s.command(":TIMebase:MODE MAIN")
        bench()


def t_counter(s):
    """:MEASure:COUNter: square exact; a sine next to the square counts its
    crosstalk unless HF reject is on; a level outside the signal answers
    9.9E37 at once and measure() says why (no hang - GPIB 2026-12-06);
    NORMal sweep without triggers is refused before any :MEASure query."""
    base_setup(s, 2e-3)
    f = s.measure("COUNter", QC)
    report(":MEASure:COUNter on the 1.2 kHz square", f and abs(f / 1200 - 1) < 0.005, f"{f} Hz")
    if no_sine("COUNter on the sine with :TRIGger:HFReject"):
        return
    f_sine = bench("sine")
    s.command(":TIMebase:SCALe 2e-3")
    s.trigger_edge(SC, "POS", level=SINE_MID, sweep="AUTO")
    s.command(":TRIGger:HFReject 1")
    time.sleep(1)
    try:
        f = s.measure("COUNter", SC)
        report(":MEASure:COUNter on the sine with :TRIGger:HFReject 1", f and abs(f / f_sine - 1) < 0.005,
               f"{f} Hz vs generator {f_sine:.2f} Hz")
    finally:
        s.command(":TRIGger:HFReject 0")
    s.command(f":TRIGger:EDGE:LEVel 2.2,{SN}")   # above the sine (max 1.65 V), in range
    time.sleep(0.5)
    try:
        t0 = time.monotonic()
        v = s.measure("COUNter", SC)
        dt = time.monotonic() - t0
        report(":MEASure:COUNter, level outside the signal -> 9.9E37 at once + reason",
               v is None and dt < 4 and "outside" in (s.note or ""), f"{dt:.2f} s; {s.note}")
        # NORMal sweep, trigger level above the sine: no triggers - measure()
        # must refuse before sending anything (the query would hang the link)
        s.command(":TRIGger:SWEep NORMal")
        s.run()
        time.sleep(1)                    # a trigger latched under AUTO must not count
        sent, real = [], s.write

        def spy(cmd):
            if cmd.upper().startswith(":MEAS"):
                sent.append(cmd)
            real(cmd)
        s.write = spy
        try:
            v = s.measure("VMIN", SC)
        finally:
            s.write = real
        report("measure refuses NORMal sweep without triggers", v is None and not sent
               and "NORMal sweep without triggers" in (s.note or ""),
               f"sent {sent or 'nothing'}; {(s.note or '')[:50]}")
    finally:
        s.command(":TRIGger:SWEep AUTO")
        s.command(f":TRIGger:EDGE:LEVel {SINE_MID},{SN}")
    bench()


def t_markers(s):
    base_setup(s)
    for c in (":MARKer:MODE MANual", f":MARKer:X1Y1source {QN}", f":MARKer:X2Y2source {QN}",
              ":MARKer:Y1Position 0.5", ":MARKer:Y2Position 4.5"):
        s.command(c)
    yd = num(s, ":MARKer:YDELta?")
    report(":MARKer:Y1/Y2Position + YDELta", abs(yd - 4.0) < 0.05, f"{yd} V")
    # X cursors on the measured edges of a square high pulse -> XDELta = pulse
    # width; setting X1Position switches the cursors to MANual by itself
    s.command(":MARKer:MODE OFF")
    s.acquire_single()
    rise = num(s, f":MEASure:TEDGe? +1,{QC}")
    fall = num(s, f":MEASure:TEDGe? -1,{QC}")
    if fall < rise:
        fall += 1 / 1200.0
    width = s.measure("PWIDth", QC)
    s.command(f":MARKer:X1Position {rise}")
    mode = s.query(":MARKer:MODE?")
    s.command(f":MARKer:X2Position {fall}")
    x1, x2, xd = (num(s, f":MARKer:{q}?") for q in ("X1Position", "X2Position", "XDELta"))
    res = 2e-3 / 500  # one display pixel at 200 us/div
    report(":MARKer:X1/X2Position + XDELta on the pulse edges", mode.startswith("MAN") and width
           and abs(xd - (x2 - x1)) < 1e-9 and abs(xd - width) < 2 * res + 0.01 * width,
           f"mode {mode}, X1 {x1 * 1e6:.0f} us, X2 {x2 * 1e6:.0f} us, XDELta {xd * 1e6:.0f} us, "
           f"PWIDth {width and width * 1e6:.0f} us")
    s.command(":MARKer:MODE OFF")
    s.run()


def t_measure(s):
    base_setup(s)
    # right after a setup change the record is cleared: 9.9E+37 until the next sweep
    s.command(":TIMebase:SCALe 0.0005")
    first = s.measure("FREQuency", QC, retries=0)
    s.command(":TIMebase:SCALe 0.0002")
    f = s.measure("FREQuency", QC)
    report("measure right after a setup change (9.9E+37 retry)", f and 1100 < f < 1300,
           f"without retry {first}, with {f}")
    s.command(f":MEASure:SOURce {QN}")
    f = num(s, ":MEASure:FREQuency?")
    report(":MEASure:SOURce + query without source", 1100 < f < 1300, f"{f} Hz")
    report(":MEASure:XMIN? / :SHOW?", s.measure("XMIN", QC) is not None
           and s.query(":MEASure:SHOW?").strip() in ("1", "+1"))
    w = s.measure("PWIDth", QC)
    s.define_delay("+1", "-1", f"{QN},{QN}")  # works around the -221 quirk
    d = s.measure("DELay", f"{QC},{QC}")
    s.define_delay("+1", "+1", f"{QN},{QN}")
    report(":MEASure:DEFine DELay (+1 -> -1 = pulse width)", d and w and abs(d - w) < 0.05 * w,
           f"delay {d} s, +width {w} s")
    base_setup(s, 20e-9)
    s.trigger_edge(QC, "POS", level=SQ_MID, sweep="NORMal")
    s.run()
    time.sleep(1)
    r1 = measure_retry(s, "RISetime", QC)
    s.command(":MEASure:DEFine THResholds,PERCent,80,50,20")
    time.sleep(1)
    r2 = measure_retry(s, "RISetime", QC)
    s.command(":MEASure:DEFine THResholds,PERCent,90,50,10")
    report(":MEASure:DEFine THResholds 20-80 % < 10-90 %", r1 and r2 and r2 < r1,
           f"{ns(r1)} -> {ns(r2)} ns")
    s.command(":MEASure:CLEar")
    report(":MEASure:CLEar", no_errors(s)[0])

    # the same full-scale sine on both DACs (cosine generator): 0 deg, or 180 deg
    # inverted (inverting a scaled wave does not give a clean 180 deg); with one
    # DAC channel only the sine measurements
    if no_sine("sine: FREQ = generator, VRMS = sqrt(avg^2 + (Vpp/2)^2/2)"):
        return
    if DUAL:
        cases, chans, names = (((), 0.0), ((2,), 180.0)), (1, 2), ("CHANnel1", "CHANnel2")
    else:
        skip(":MEASure:PHASe 0 / 180 deg (DAC sines)", "needs both analog channels on the DACs")
        cases, chans, names = (((), None),), (SINE_DAC,), (SN,)
    got = {}
    for inv, want in cases:
        base_setup(s, 200e-6)  # before the sine: base_setup restarts the bench
        f_cw = float(custom(f"print(siggen.cw(1104, {chans!r}, invert={inv!r}))"))
        for ch in names:
            s.command(f":{ch}:SCALe 0.5")
            s.command(f":{ch}:OFFSet 1.7")
        s.trigger_edge(SC, "POS", level=1.7, sweep="AUTO")
        time.sleep(1)
        if not inv:
            got = {q: (measure_median if q in ("VAVerage", "VRMS") else measure_retry)(s, q, SC)
                   for q in ("FREQuency", "VPP", "VAVerage", "VRMS")}
        if want is not None:
            ph = measure_retry(s, "PHASe", "CHAN1,CHAN2")
            report(f":MEASure:PHASe {want:.0f} deg (DAC sines{' inverted' if inv else ''})",
                   ph is not None and abs((ph - want + 180) % 360 - 180) < 5, f"{ph} deg")
    bench()
    f, vpp, avg, rms = (got[q] for q in ("FREQuency", "VPP", "VAVerage", "VRMS"))
    rms_want = math.sqrt(avg ** 2 + (vpp / 2) ** 2 / 2) if avg and vpp else None
    report("sine: FREQ = generator, VRMS = sqrt(avg^2 + (Vpp/2)^2/2)",
           f and abs(f - f_cw) < 0.01 * f_cw and rms and abs(rms - rms_want) < 0.03 * rms_want,
           f"{f} Hz vs {f_cw:.1f}; Vpp {vpp}, avg {avg}, VRMS {rms} vs {rms_want and round(rms_want, 4)}")


def _lit(tiff):
    """(x, y) of the lit pixels of a 1-bit GRATicule image (y grows downwards)."""
    w, _h, _bps, raw = tiff_bitmap(tiff)
    stride = (w + 7) // 8
    return [(x, y) for y in range(len(raw) // stride) for x in range(w)
            if raw[y * stride + x // 8] >> (7 - x % 8) & 1]


def _xy_shape(tiff):
    """Lit pixels of a 1-bit GRATicule image -> (share on the fitted ellipse,
    30-degree sectors hit, correlation of X with Y (Y up))."""
    pts = _lit(tiff)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    rx, ry = max(1, (max(xs) - min(xs)) / 2), max(1, (max(ys) - min(ys)) / 2)
    u = [((x - cx) / rx, (cy - y) / ry) for x, y in pts]
    ring = sum(1 for a, b in u if 0.85 < math.hypot(a, b) < 1.15) / len(u)
    sectors = len({int(math.degrees(math.atan2(b, a)) % 360 // 30) for a, b in u})
    corr = sum(a * b for a, b in u) / math.sqrt(sum(a * a for a, _ in u) * sum(b * b for _, b in u))
    return ring, sectors, corr


def _ext_direct(s, gpio):
    """True when ``gpio`` reaches EXT unattenuated (the Z axis needs > 1.4 V at
    the connector; through a 10:1 probe only 0.33 V arrives)."""
    esp(f"from machine import Pin, PWM; p = PWM(Pin({gpio}), freq=1000, duty_u16=32768)")
    s.command(":EXTernal:PROBe 1")
    s.trigger_edge("EXT", "POS", level=1.0, sweep="NORMal")
    direct = fires(s, 1.0)
    esp(f"p.deinit(); Pin({gpio}, Pin.OUT, value=0)")
    return direct


def _z_axis(s):
    """XY Z axis = EXT: > 1.4 V hides the trace.  GPIO4 is switched in step with
    the DAC samples (siggen.xy(blank=...)).  t = 0..180 deg is the upper half
    of the circle (Y = DAC2 = sin t > 0), or the right half when CH1 is on DAC2."""
    swapped = RIG.dac("CHAN1") == 2
    esp("siggen.xy()")
    time.sleep(1.5)
    full = _lit(s.screen_image(area="GRATicule"))
    xs, ys = [p[0] for p in full], [p[1] for p in full]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    esp(f"from machine import Pin; Pin({Z_GPIO}, Pin.OUT, value=1)")
    time.sleep(1.5)
    hidden = len(_lit(s.screen_image(area="GRATicule")))
    report("XY Z axis: EXT high blanks the whole trace", hidden < 0.02 * len(full),
           f"{len(full)} -> {hidden} lit pixels")
    share = {}
    for blank in ((0, 180), (180, 360)):
        esp(f"siggen.xy(blank={blank})")
        time.sleep(1.5)
        p = _lit(s.screen_image(area="GRATicule"))
        share[blank] = sum(1 for x, y in p if (x > cx if swapped else y < cy)) / max(1, len(p))
    half = "right" if swapped else "upper"
    report("XY Z axis in step with the figure: one half hidden",
           share[(0, 180)] < 0.2 and share[(180, 360)] > 0.8,
           f"share of the trace in the {half} half: {share[(0, 180)]:.2f} / {share[(180, 360)]:.2f}")


def t_timebase(s):
    base_setup(s)
    if DUAL:
        # Z = siggen.xy(blank=...) on GPIO4, only when that reaches EXT directly
        direct = RIG.ext == Z_GPIO and _ext_direct(s, Z_GPIO)
        # XY: X = CH1, Y = CH2 on the two DACs (cos / sin) -> circle; in phase -> diagonal
        f = float(custom("print(siggen.xy())"))
        for c in (":CHANnel1:SCALe 0.5", ":CHANnel1:OFFSet 1.65", ":CHANnel2:SCALe 0.5",
                  ":CHANnel2:OFFSet 1.65", ":TIMebase:MODE XY"):
            s.command(c)
    else:
        s.command(":TIMebase:MODE XY")  # the mode switch itself needs no signal
    s.run()
    xy = s.query(":TIMebase:MODE?")
    tm = s.query(":TRIGger:MODE?")
    report(":TIMebase:MODE XY (trigger -> NONE)", xy.startswith("XY") and tm == "NONE", f"{xy}/{tm}")
    if DUAL:
        time.sleep(2)
        ring, sectors, corr = _xy_shape(s.screen_image(area="GRATicule"))
        report("XY: cos / sin on the two DACs draws a circle", ring > 0.9 and sectors == 12 and abs(corr) < 0.2,
               f"{f:.0f} Hz, {ring:.0%} of pixels on the ellipse, {sectors}/12 sectors, corr {corr:.2f}")
        esp("siggen.xy(phase_deg=0)")
        time.sleep(2)
        _, _, corr0 = _xy_shape(s.screen_image(area="GRATicule"))
        esp("siggen.xy(phase_deg=180)")
        time.sleep(2)
        _, _, corr180 = _xy_shape(s.screen_image(area="GRATicule"))
        report("XY: 0 deg -> rising diagonal, 180 deg -> falling", corr0 > 0.95 and corr180 < -0.95,
               f"corr {corr0:.2f} / {corr180:.2f}")
        if direct:
            _z_axis(s)
        elif RIG.ext != Z_GPIO:
            skip("XY Z axis (EXT) blanking", f"needs GPIO{Z_GPIO} wired to EXT (siggen.xy(blank=...))")
        else:
            skip("XY Z axis (EXT) blanking", f"GPIO{Z_GPIO} reaches EXT through a 10:1 probe - Z needs "
                 "> 1.4 V at the connector, set the probe to 1x")
    else:
        skip("XY figures (circle, diagonals, Z axis)", "need both analog channels on the DACs")
    s.command(":TIMebase:MODE MAIN")
    base_setup(s)
    s.command(":TIMebase:MODE ROLL")
    s.command(":TIMebase:SCALe 0.5")  # ROLL needs >= 500 ms/div (-222 below)
    s.run()
    time.sleep(6)  # fill one screen: reading an empty ROLL record hangs the query
    running = s.is_running()
    s.stop()
    t, v, _ = s.capture(QC, check=False)
    report(":TIMebase:MODE ROLL runs untriggered, data readable",
           running and s.query(":TIMebase:MODE?").startswith("ROLL") and len(v) > 100, f"{len(v)} pts")
    s.command(":TIMebase:MODE MAIN")


def t_trigger(s):
    if not no_sine("edge / filter / glitch triggers on the DAC sine"):
        _trigger_sine(s)
    _trigger_square(s)


def _rising(s):
    """The sine rises through the trigger point of the last record."""
    return num(s, f":MEASure:VTIMe? 2e-4,{SC}") > num(s, f":MEASure:VTIMe? -2e-4,{SC}")


def _trigger_sine(s):
    # -- the 140 Hz bench sine carries the DAC's small code-step glitches: a plain
    #    edge trigger lands on the WRONG slope 30-65 % of the time.  HF reject
    #    (50 kHz low-pass) always fixes it; noise reject (hysteresis) only while
    #    the noise stays below its hysteresis (6-8 -> 0-1 of 20 without the EXT
    #    probe on the rig, 13 -> 9 with it)
    base_setup(s, 2e-3, "sine")

    def wrong_slopes(slope, lev, n=20):
        s.trigger_edge(SC, slope, level=lev, sweep="NORMal")
        fires(s, 1.0)  # the first record after a trigger change may use the old setup
        bad, at = 0, []
        for _ in range(n):
            at.append(vt0(s))
            bad += _rising(s) != (slope == "POS")
        return bad, at

    res = {}
    for nrej, hfr in ((0, 0), (1, 0), (0, 1)):
        s.command(f":TRIGger:NREJect {nrej}")
        s.command(f":TRIGger:HFReject {hfr}")
        res[(nrej, hfr)] = wrong_slopes("POS", 0.34)
    s.command(":TRIGger:NREJect 0")
    hyst = sum(res[(1, 0)][1]) / 20 - sum(res[(0, 1)][1]) / 20
    plain = res[(0, 0)][0]
    # plain and NREJ counts are both ~binomial(20, ~0.5): "NREJ <= plain" alone
    # failed ~40 % of runs by chance.  +8 = ~2.5 sigma of their difference.
    report(":TRIGger:HFReject removes wrong-slope triggers, :NREJect not clearly worse",
           plain >= 3 and res[(1, 0)][0] <= plain + 8 and res[(0, 1)][0] == 0,
           f"wrong slope of 20: plain {res[(0, 0)][0]}, NREJ {res[(1, 0)][0]}, HFR {res[(0, 1)][0]}; "
           f"NREJ hysteresis moves the trigger point {hyst * 1e3:+.0f} mV")

    # -- level, slope and coupling (with HF reject, see above)
    mean = measure_median(s, "VAVerage", SC)
    cases = [("POS", "DC", 1.2, 1.2), ("NEG", "DC", 0.5, 0.5), ("POS", "DC", 0.34, 0.34)]
    if mean is None:
        # 9.9E37 = trace clipped at the screen edge (crosstalk on SC after a
        # rewire, 2026-12-07): one FAIL, not a crash hiding the checks below
        report("edge POS AC level 0.34 V -> sine mean + 0.34 V rising", False,
               f"no AC reference: VAVerage {SC} invalid ({s.note or 'scope answered 9.9E37 - trace clipped?'})")
    else:
        cases.append(("POS", "AC", 0.34, mean + 0.34))
    for slope, coup, lev, want in cases:
        s.trigger_edge(SC, slope, level=lev, sweep="NORMal")
        s.command(f":TRIGger:EDGE:COUPling {coup}")
        fires(s, 1.0)
        got = []
        for _ in range(3):
            v = vt0(s)
            got.append((v, v is not None and _rising(s)))
        # with HF reject the falling-edge point lies ~55 mV (0.22 div) below the
        # level on CH2, the rising one 15-25 mV above (2026-12-04)
        ok = all(v is not None and abs(v - want) < 0.08 and r == (slope == "POS") for v, r in got)
        report(f"edge {slope} {coup} level {lev} V -> sine {want:.2f} V {'rising' if slope == 'POS' else 'falling'}",
               ok, f"at t0: {[(v and round(v, 3), 'up' if r else 'down') for v, r in got]}")
    s.command(":TRIGger:EDGE:COUPling DC")
    s.command(":TRIGger:HFReject 0")

    # -- trigger filters on 140 Hz / 20 kHz / 300 kHz sines: HF reject = 50 kHz
    #    low-pass; LF reject = 50 kHz high-pass, its level counts from the mean
    #    (0.34 V also fired at 20 kHz: ~0.29 V passes the high-pass there; 20 kHz
    #    stops at 0.4 V, 300 kHz fires up to >= 0.7 V - 0.5 V has margin both ways)
    expect = {("OFF", 1.2): (1, 1, 1), ("HFReject", 1.2): (1, 1, 0), ("LFReject", 0.5): (0, 0, 1)}
    seen = {k: [] for k in expect}
    for f in (140, 20e3, 300e3):
        fr = float(custom(f"print(siggen.cw({f}, ({SINE_DAC},), scale=1, half=-1))"))
        s.command(f":TIMebase:SCALe {1 / fr / 2:.3g}")
        for rej, lev in expect:
            s.trigger_edge(SC, "POS", level=lev, sweep="NORMal")
            s.command(f":TRIGger:EDGE:REJect {rej}")
            seen[(rej, lev)].append(int(fires(s, 1.0)))
        s.command(":TRIGger:EDGE:REJect OFF")
    for (rej, lev), want in expect.items():
        report(f"REJect {rej} @ {lev} V fires at 140 Hz/20 kHz/300 kHz = {want}",
               tuple(seen[(rej, lev)]) == want, str(tuple(seen[(rej, lev)])))
    # COUPling LFReject is the same filter (REJ OFF afterwards would switch it off)
    s.trigger_edge(SC, "POS", level=0.5, sweep="NORMal")
    s.command(":TRIGger:EDGE:COUPling LFReject")
    rej = s.query(":TRIGger:EDGE:REJect?")
    hi = fires(s, 1.0)  # still 300 kHz
    custom(f"siggen.cw(140, ({SINE_DAC},), scale=1, half=-1)")
    s.command(":TIMebase:SCALe 2e-3")
    lo = fires(s, 1.0)
    report("COUPling LFReject = REJect LFReject", rej.startswith("LFR") and hi and not lo,
           f"REJ? {rej}, 300 kHz {'fires' if hi else 'no'}, 140 Hz {'fires' if lo else 'no'}")
    s.command(":TRIGger:EDGE:COUPling DC")
    s.command(":TRIGger:EDGE:REJect OFF")

    # -- a real glitch: the full-scale cosine spikes to 3.3 V for ~300 ns at every
    #    rising mid crossing; the bench sine never gets above 1.65 V
    #    Noise reject on: where the slow sine itself crosses 2.5 V its ~40 mV
    #    DAC-step ripple makes < 20 ns "pulses" (search -> [0, 20 ns] on CH2,
    #    2026-12-04); the hysteresis removes them, the 1.6 V spike stays.
    custom(f"siggen.cw(140, ({SINE_DAC},))")
    for c in (f":{SN}:SCALe 0.5", f":{SN}:OFFSet 1.7", ":TIMebase:SCALe 500e-9", ":TRIGger:NREJect 1"):
        s.command(c)
    s.trigger_glitch(SC, less=2e-6, polarity="POS", sweep="NORMal")
    s.command(":TRIGger:GLITch:LEVel 2.5")
    spike = fires(s, 1.5)
    peak = s.measure("VMAX", SC) if spike else None
    # spikes vary (~200-650 ns above 2.5 V) and not every crossing has one:
    # 1 s per bisection step so a short one turns up in time
    r = s.find_pulse_width(SC, "POS", lo=20e-9, hi=20e-6, wait=1.0, level=2.5)
    bench("sine")
    s.trigger_glitch(SC, less=2e-6, polarity="POS", sweep="NORMal")
    s.command(":TRIGger:GLITch:LEVel 2.5")
    clean = fires(s, 1.0)
    s.command(":TRIGger:NREJect 0")
    report("analog glitch trigger catches the DAC spike (< 2 us above 2.5 V)", spike and not clean,
           f"spike peak {peak} V; bench sine {'fires (wrong)' if clean else 'no trigger'}")
    mid = math.sqrt(r[0] * r[1]) if r and r[0] > 0 and r[1] < 1 else None
    report(f"pulse-width on {SC} with level 2.5 V: spike 50 ns-1.5 us", mid and 50e-9 < mid < 1.5e-6,
           f"{r and [f'{x * 1e9:.0f}' for x in r]} ns")


def _trigger_square(s):
    base_setup(s)
    for less, expect_fire in ((500e-6, True), (300e-6, False)):  # square high pulses = 417 us
        s.trigger_glitch(QC, less=less, sweep="NORMal")
        s.command(f":TRIGger:GLITch:LEVel {SQ_MID}")
        got = fires(s, 1.5)
        report(f"analog glitch {QC} < {less * 1e6:.0f} us", got == expect_fire, "fires" if got else "no trigger")
    report(":TRIGger:GLITch:LEVel", abs(num(s, ":TRIGger:GLITch:LEVel?") - SQ_MID) < 0.05)
    s.trigger_edge(QC, "POS", level=SQ_MID, sweep="NORMal")
    s.command(":TRIGger:HOLDoff 1.5e-3")
    hold = num(s, ":TRIGger:HOLDoff?")
    report(":TRIGger:HOLDoff set (still triggers)", abs(hold - 1.5e-3) < 1e-6 and fires(s))
    s.command(":TRIGger:HOLDoff 60e-9")


def t_external(s):
    for c in (":EXTernal:BWLimit 0", ":EXTernal:IMPedance ONEMeg", ":EXTernal:PROBe 10",
              ":EXTernal:UNITs VOLT"):
        s.command(c)
    rng = num(s, ":EXTernal:RANGe?")
    s.command(":EXTernal:PROBe 1")
    s.trigger_edge("EXT", "POS", level=1.0, sweep="AUTO")
    report(":EXTernal (range follows probe 10:1)", abs(rng - 50) < 0.1 and no_errors(s)[0], f"{rng} V")
    # compatibility only: 0/OFF is the one legal value; HF reject limits EXT instead
    s.command(":EXTernal:BWLimit 1")
    err = s.errors()
    report(":EXTernal:BWLimit 1 refused (-220), reads 0", any(c == -220 for c, _ in err)
           and s.query(":EXTernal:BWLimit?").strip() in ("0", "+0"), str(err))


def t_calibrate(s):
    label = s.query(":CALibrate:LABel?").strip().strip('"')
    protected = s.query(":CALibrate:SWITch?").startswith("PROT")
    try:
        s.command(':CALibrate:LABel "CLAUDE TEST"')
        err = s.errors()
        got = s.query(":CALibrate:LABel?").strip().strip('"')
        if protected:  # rear-panel CAL switch protects the label too
            report(":CALibrate:LABel refused while CAL switch = PROT", err and got == label, str(err))
        else:
            report(":CALibrate:LABel set", got == "CLAUDE TEST", got)
    finally:
        if not protected:
            s.command(f':CALibrate:LABel "{label}"')
    report(":CALibrate:LABel restored", s.query(":CALibrate:LABel?").strip().strip('"') == label, label)
    report(":CALibrate:SWITch? / :TIME? / :DATE?", s.query(":CALibrate:SWITch?") in ("PROT", "UNPR")
           and len(s.query(":CALibrate:TIME?").split(",")) == 3
           and len(s.query(":CALibrate:DATE?").split(",")) == 3)


def t_system(s):
    s.command(":SYSTem:LOCK ON")
    on = s.query(":SYSTem:LOCK?")
    s.command(":SYSTem:LOCK OFF")
    report(":SYSTem:LOCK ON/OFF", on.strip() in ("1", "+1") and s.query(":SYSTem:LOCK?").strip() in ("0", "+0"))
    report("*OPT? / :SERial?", s.query("*OPT?").count(",") == 1 and len(s.query(":SERial?")) >= 8)
    # the Programmer's Guide reads the on-screen advisory with :SYSTem:DSP?; A.02.31
    # does not know the query (-113, 2026-12-06) - flags a firmware that does
    s.errors()
    try:
        s.query(":SYSTem:DSP?", timeout=2)
        dsp = "answered"
    except ScopeError:
        s.transport.reset_input()
        dsp = "no answer"
    e = s.errors()
    report(":SYSTem:DSP? unknown on A.02.31 (-113)", dsp == "no answer" and any(c == -113 for c, _ in e),
           f"{dsp}, {e}")


def t_waveform(s):
    base_setup(s)
    s.acquire_single()
    t, v1, pre = s.capture(QC, check=False)
    s.command(":WAVeform:UNSigned 0")
    pre0 = s.preamble()
    raw = s.queryblock(":WAVeform:DATA?")
    _, v0 = decode_waveform(pre0, raw, fmt="BYTE", unsigned=False)
    s.command(":WAVeform:UNSigned 1")
    diff = max(abs(a - b) for a, b in zip(v0, v1) if a is not None and b is not None)
    report(":WAVeform:UNSigned 0 (signed BYTE) decodes the same", diff < 1e-6, f"max diff {diff}")
    s.setup_waveform(QC, "WORD", 1000, byteorder="MSBFirst")
    raw = s.queryblock(":WAVeform:DATA?")
    _, vm = decode_waveform(s.preamble(), raw, fmt="WORD", byteorder="MSBFirst")
    diff = max(abs(a - b) for a, b in zip(vm, v1) if a is not None and b is not None)
    report(":WAVeform:BYTeorder MSBFirst (WORD)", diff < pre["yincrement"] * 1.01, f"max diff {diff:.4g} V")
    s.command(":WAVeform:BYTeorder LSBFirst")
    s.setup_waveform(QC, "BYTE", 1000)
    p = s.preamble()
    single = {k: num(s, f":WAVeform:{q}?") for k, q in (("xincrement", "XINCrement"),
              ("xorigin", "XORigin"), ("xreference", "XREFerence"), ("yincrement", "YINCrement"),
              ("yorigin", "YORigin"), ("yreference", "YREFerence"))}
    report(":WAVeform:X*/Y* queries match the preamble",
           all(abs(single[k] - p[k]) <= 1e-9 * max(1, abs(p[k])) for k in single))
    s.command(":WAVeform:VIEW MAIN")
    report(":WAVeform:VIEW / :COUNt? / :TYPE?", no_errors(s)[0] and s.query(":WAVeform:TYPE?") in
           ("NORM", "PEAK", "AVER"))
    s.run()


def t_print(s, floppy=False):
    img = s.queryblock(":PRINt? BMP", timeout=30)
    report(":PRINt? BMP to the controller", img[:2] == b"BM" and len(img) > 100000, f"{len(img)} B")
    if not floppy:
        return
    # A failed disk print ("No disk in drive" on screen) queues NO error - only
    # *ESR? bit 4 (EXE) shows it.  CSV refuses FACTors ON (-221).
    for fmt in ("TIFF", "CSV", "BMP"):
        gray = 0 if fmt == "CSV" else 1  # CSV refuses GRAYscale ON (-221)
        for c in (":HARDcopy:DESTination FLOPpy", f":HARDcopy:FORMat {fmt}", ":HARDcopy:FACTors 0",
                  ":HARDcopy:FFEed 0", f":HARDcopy:GRAYscale {gray}"):
            s.command(c)
        s.query("*ESR?")  # clear
        t0 = time.monotonic()
        s.command(":PRINt")
        s.sync(timeout=120)
        # *OPC? returns before the floppy write ends, and a :PRINt sent while the
        # previous file is still being written is dropped silently (a TIFF sent
        # 30 s after a BMP was lost).  Measured: TIFF ~45 s, CSV ~57 s, BMP ~60 s.
        time.sleep(75)
        esr = int(s.query("*ESR?"))
        ok, e = no_errors(s)
        report(f":HARDcopy FLOPpy {fmt} + :PRINt", ok and not esr & 16,
               f"ESR={esr}, {time.monotonic() - t0:.0f} s {e or ''}")


def _lows(t, v, thr):
    """(start, width) in us of every low pulse completed inside the record."""
    out, start = [], None
    for i in range(1, len(v)):
        if v[i - 1] is None or v[i] is None:
            continue
        if v[i - 1] >= thr > v[i]:
            start = t[i]
        elif v[i - 1] < thr <= v[i] and start is not None:
            out.append((start * 1e6, (t[i] - start) * 1e6))
            start = None
    return out


def _tv_frame(s, ch, pos):
    """Acquire one TV-triggered record of ``ch`` (window centred at ``pos``);
    returns (first broad pulse in lines before t0, last hsync -> first
    equalising pulse gap [us], pulses) or None when the trigger does not fire."""
    s.command(f":TIMebase:POSition {pos}")
    if not fires(s, 3.0):
        return None
    t, v, _ = s.capture(ch, points=2000, check=False)
    p = _lows(t, v, 1.65)
    first_b = next((st for st, w in p if w > 15), None)
    if first_b is None:
        return None, None, p
    hs = [st for st, w in p if st < first_b and 3.5 < w < 15]
    eqs = [st for st, w in p if st < first_b and w <= 3.5]
    return first_b, (eqs[0] - hs[-1] if hs and eqs else None), p


def t_tv(s):
    """Composite sync from the RMT on the square channel's GPIO: blanking
    3.3 V, sync tip 0 V, interlaced PAL (625/50) and NTSC (525/60), no picture."""
    # field 1 starts after a half line (PAL) / a full line (NTSC) from the
    # last normal hsync to the first equalising pulse; line N of a field ends
    # N - first_line lines after the field's first broad pulse
    cases = {"PAL": (64.0, {"FIELD1": 32, "FIELD2": 64}, {("LINEField1", 10): 9.0, ("LINEField2", 322): 8.5}),
             "NTSC": (63.556, {"FIELD1": 64, "FIELD2": 32}, {("LINEField1", 10): 6.0, ("LINEField2", 12): 8.5})}
    for c in (f":{QN}:SCALe 1", f":{QN}:OFFSet 1.65", f":{QN}:DISPlay 1", ":TIMebase:MODE MAIN",
              ":TIMebase:SCALe 100e-6", ":TIMebase:REFerence CENTer", ":POD1:DISPlay 0", ":POD2:DISPlay 0"):
        s.command(c)
    try:
        for std, (line_us, gaps, lines) in cases.items():
            custom(f"siggen.tv({SQ_GPIO}, '{std}')")
            s.command(":TRIGger:MODE TV")
            for c in (f":TRIGger:TV:SOURce {QN}", f":TRIGger:TV:STANdard {std}",
                      ":TRIGger:TV:POLarity NEGative", ":TRIGger:SWEep NORMal"):
                s.command(c)
            for mode, gap in gaps.items():
                s.command(f":TRIGger:TV:MODE {mode}")
                r = _tv_frame(s, QC, -300e-6)
                ok = r and r[0] is not None and abs(r[0] + 27.5) < 2 and r[1] and abs(r[1] - gap) < 3
                report(f"TV {std} {mode}: trigger 1 broad pulse into the right field", ok,
                       f"first broad {r and r[0] and round(r[0], 1)} us, hsync->eq gap {r and r[1] and round(r[1], 1)} us "
                       f"(want {gap})" if r else "no trigger")
            for (mode, n), want in lines.items():
                s.command(f":TRIGger:TV:MODE {mode}")
                s.command(f":TRIGger:TV:LINE {n}")
                r = _tv_frame(s, QC, -400e-6)
                got = -r[0] / line_us if r and r[0] is not None else None
                report(f"TV {std} {mode} line {n}: {want} lines after the vertical sync",
                       got is not None and abs(got - want) < 0.1, f"{got and round(got, 2)} lines")
            # every sync pulse counts (in the vertical interval also equalising/broad)
            s.command(":TRIGger:TV:MODE ALLLines")
            hits = []
            for _ in range(3):
                r = _tv_frame(s, QC, 0)
                hits.append(next((round(w, 1) for st, w in r[2] if abs(st) < 1.5), None) if r else None)
            report(f"TV {std} ALLLines: trigger on a sync pulse", None not in hits,
                   f"width of the pulse starting at t0: {hits} us")
        s.command(":TRIGger:TV:MODE LINE")
        mode_line = s.query(":TRIGger:TV:MODE?")
        report("TV MODE LINE reads back as ALLLines (one line per field selected via LINEField1/2)",
               mode_line.startswith("ALLL"), mode_line)
    finally:
        s.command(":TRIGger:MODE EDGE")
        s.command(":TIMebase:POSition 0")
        bench()


def t_config(s):
    """Commands this bench cannot exercise functionally: settable + read back."""
    s.command(":TRIGger:MODE CAN")
    for c in (":TRIGger:CAN:SAMPlepoint 75", ":TRIGger:CAN:PATTern:ID:MODE STANdard",
              ":TRIGger:CAN:ACKNowledge 0", ":TRIGger:CAN:PATTern:DATA:LENGth 4",
              ':TRIGger:CAN:PATTern:ID "0x123","0x7FF"', ':TRIGger:CAN:PATTern:DATA "0x11223344","0xFFFFFFFF"'):
        s.command(c)
    ok_cfg = no_errors(s)[0]
    s.command(":TRIGger:CAN:TRIGger IDData")
    err = s.errors()
    report("CAN module parameters accepted, ID/DATA trigger refused (-220)", ok_cfg
           and any(c == -220 for c, _ in err), str(err))
    s.command(":TRIGger:MODE EDGE")
    prot = [s.query(q) for q in (":CHANnel1:PROTection?", ":EXTernal:PROTection?")]
    s.command(":CHANnel1:PROTection:CLEar")
    report("PROTection / OVL registers answer (no 50-ohm inputs here)",
           prot == ["NORM", "NORM"] and int(s.query(":OVLRegister?")) == 0 and no_errors(s)[0], str(prot))
    s.command(":CHANnel1:PROBe:SKEW 1e-9")
    report(":CHANnel:PROBe:SKEW refused (54640 only)", any(c == -222 for c, _ in s.errors()))
    try:
        s.query(":TRIGger:USB:SPEed?", timeout=1.5)
        usb = []
    except ScopeError:
        s.transport.reset_input()
        usb = s.errors()
    report("USB trigger not in this firmware (-310)", any(c == -310 for c, _ in usb), str(usb))


def t_selftest(s):
    t0 = time.monotonic()
    r = s.selftest(timeout=180)
    report("*TST? self-test", r == 0, f"{r} in {time.monotonic() - t0:.0f} s")


TESTS = {"status": t_status, "macros": t_macros, "setup": t_setup, "trace": t_trace_memory,
         "display": t_display, "acquire": t_acquire, "channel": t_channel, "math": t_math,
         "markers": t_markers, "measure": t_measure, "power": t_power, "zoom": t_zoom,
         "counter": t_counter, "timebase": t_timebase,
         "trigger": t_trigger, "tv": t_tv, "external": t_external, "calibrate": t_calibrate,
         "system": t_system, "waveform": t_waveform, "config": t_config, "print": t_print,
         "selftest": t_selftest}


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--esp", default=default_port())
    p.add_argument("--pinmap", help="rig wiring (default: $ESP_TESTBENCH_PINMAP or pinmap.json)")
    p.add_argument("--upload", action="store_true", help="copy siggen.py to the board first")
    p.add_argument("--only", nargs="+", choices=list(TESTS))
    p.add_argument("--floppy", action="store_true", help="also write files to the floppy")
    p.add_argument("--slow", action="store_true", help="include *TST? (~1 min)")
    args = p.parse_args(argv)
    if not args.esp:
        p.error("--esp or $ESP_TESTBENCH_PORT required (no ESP32 board found)")
    names = args.only or [n for n in TESTS if n != "selftest" or args.slow]
    _roles(Rig(args.pinmap))
    print(RIG.describe())
    print(f"sine {SC or '-'}" + (f" (DAC{SINE_DAC})" if SC else "") + f", square {QN} (GPIO{SQ_GPIO})"
          + ("; one channel - the signals take turns" if SHARED else "") + ("; XY/phase on" if DUAL else ""))
    t0 = time.monotonic()
    global ESP
    ESP = Repl(args.esp)
    if args.upload:
        ESP.put(os.path.join(HERE, "siggen.py"))
    ESP.soft_reset()  # kills generator threads left by earlier sessions
    esp("import siggen")
    bench()
    try:
        return _run(names, args, t0)
    finally:
        esp("siggen.quiet()")
        ESP.close()


def _run(names, args, t0) -> int:
    with Scope.connect(timeout=5) as s:
        s.transport.reset_input()
        s.errors()
        orig = s.state()
        try:
            for name in names:
                try:
                    if name == "print":
                        t_print(s, args.floppy)
                    else:
                        TESTS[name](s)
                except Exception as exc:
                    import traceback
                    where = traceback.extract_tb(exc.__traceback__)[-3:]
                    report(f"{name} (crashed)", False,
                           f"{exc!r} at " + " <- ".join(f"{f.name}:{f.lineno}" for f in reversed(where)))
                    s.transport.reset_input()
                leftover = s.errors()
                if leftover:
                    print(f"      scope errors after {name}: {leftover}")
        finally:
            errs = s.restore_state(orig)
            print(f"scope restored{' with errors ' + str(errs) if errs else ''}")
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed in {time.monotonic() - t0:.0f} s"
          + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
