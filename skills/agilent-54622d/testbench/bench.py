#!/usr/bin/env python3
"""Benchmark of the skill over the configured link (RS-232 or ``gpib:N``),
comparable across machines (Windows vs Linux) and skill versions.

  A  transfers: query round trips, ``*LRN?``, waveforms, screenshots
     (``--max`` adds the MAXimum record: ~1 min over GPIB, >7 min RS-232)
  B  high-level operations: state()/restore_state(), trigger, acquire,
     measure, capture, setup learn/restore, screen_image()
  C  pixel-memory writes: trace restore of three scope-made traces
     (``bench_data/``, local only - skipped when missing) and a dither trace into PMEM2 (each read back and
     pixel-checked), write_picture of four pictures (oracle-verified by
     write_picture).  PMEM0-2 are saved first and put back.

Parts A and B need the ESP32 rig (the bench square on the square channel);
C needs no signal.  The scope setup is restored at the end.  Results go to
``bench_<label>.json``; ``--table`` turns several of them into a Markdown
table (one column per run) - see BENCHMARK.md.

  python testbench/bench.py --label windows-rs232            # ~3.5 min
  AGILENT_SCOPE_PORT=gpib:7 python testbench/bench.py --label windows-gpib --max
  python testbench/bench.py --skill OLD_SKILL_DIR --parts A B --label old
  python testbench/bench.py --table bench_*.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
rows: dict = {}


def row(part, name, secs, nbytes=None, note=""):
    rows[f"{part}: {name}"] = {"s": secs, "bytes": nbytes, "note": note}
    unit = f"{secs * 1e3:9.1f} ms" if secs < 1 else f"{secs:9.2f} s "
    rate = f" {nbytes:>8d} B {nbytes / secs / 1e3:7.2f} kB/s" if nbytes else ""
    print(f"{part}  {name:46s} {unit}{rate} {note}", flush=True)


def med(fn, n):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    return statistics.median(ts)


def blk(s, q, n=1, timeout=None):
    size = [0]

    def go():
        size[0] = len(s.queryblock(q, timeout=timeout))
    return med(go, n), size[0]


def part_a(s, t, with_max):
    t.base_setup(s, 200e-6)
    s.trigger_edge(t.QC, "POS", level=t.SQ_MID, sweep="NORMal")
    s.acquire_single()
    row("A", "*IDN? round trip (median 20)", med(lambda: s.query("*IDN?"), 20))
    row("A", ":TIMebase:SCALe? (median 20)", med(lambda: s.query(":TIMebase:SCALe?"), 20))
    row("A", ":MEASure:VPP? (median 10)", med(lambda: s.query(f":MEASure:VPP? {t.QC}"), 10))
    row("A", "*LRN? (median 3)", *blk(s, "*LRN?", 3))
    s.setup_waveform(t.QC, "BYTE", 1000)
    row("A", "waveform 1000 pts BYTE (median 3)", *blk(s, ":WAVeform:DATA?", 3))
    s.setup_waveform(t.QC, "WORD", 2000)
    row("A", "waveform 2000 pts WORD (median 3)", *blk(s, ":WAVeform:DATA?", 3))
    s.command(":WAVeform:FORMat BYTE")
    row("A", "TIFF GRATicule (1-bit)", *blk(s, ":DISPlay:DATA? TIFF,GRATicule", timeout=120))
    row("A", "TIFF SCReen (8-bit)", *blk(s, ":DISPlay:DATA? TIFF,SCReen", timeout=120))
    row("A", "BMP (:PRINt? BMP)", *blk(s, ":PRINt? BMP", timeout=180))
    if with_max:
        # one channel on = the full 2.5 M record; switch off the OTHER one
        s.command(f":CHANnel{'2' if t.QC.endswith('1') else '1'}:DISPlay 0")
        s.command(":TIMebase:SCALe 10e-3")
        s.trigger_edge(t.QC, "POS", level=t.SQ_MID, sweep="NORMal")
        s.acquire_single(timeout=10)
        s.setup_waveform(t.QC, "BYTE", "MAXimum")
        pts = s.query(":WAVeform:POINts?").strip().lstrip("+")
        row("A", f"waveform MAXimum BYTE ({pts} pts)", *blk(s, ":WAVeform:DATA?", timeout=900))


def part_b(s, t, orig):
    row("B", "state() snapshot (median 3)", med(s.state, 3))
    row("B", "restore_state() (median 3)", med(lambda: s.restore_state(orig), 3))
    t.base_setup(s, 200e-6)
    s.command(":POD1:DISPlay 1")
    row("B", "trigger_edge AUTO (median 5)",
        med(lambda: s.trigger_edge(t.QC, "POS", level=t.SQ_MID, sweep="AUTO"), 5))
    row("B", "acquire_single 200 us/div (median 5)", med(s.acquire_single, 5))
    row("B", "measure FREQuency (median 5)", med(lambda: s.measure("FREQuency", t.QC), 5))
    row("B", "errors() empty (median 5)", med(s.errors, 5))
    row("B", "capture analog 1000 pts (median 5)", med(lambda: s.capture(t.QC), 5))
    row("B", "capture POD1 1000 pts (median 5)", med(lambda: s.capture("POD1"), 5))
    lrn = s.learn()
    row("B", "learn *LRN? (median 5)", med(s.learn, 5))
    row("B", "restore :SYSTem:SETup + sync (median 3)", med(lambda: (s.restore(lrn), s.sync()), 3))
    row("B", "screen_image() default (median 2)", med(s.screen_image, 2))


def part_c(s, pmem, data_dir):
    traces = []
    for n in (1370, 4473, 31861):
        path = os.path.join(data_dir, f"trace_{n}.tif")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                traces.append((f"trace {n} B (scope-made)", f.read()))
        else:
            print(f"C: {path} missing - skipped (not in git; save your own with "
                  f"`scope.py trace save N {os.path.basename(path)}`, see BENCHMARK.md)")
    dither = pmem.frame_from_fn(
        lambda x, y: 60 <= y < 100 and ((x // 8) % 2 == 0) == (x % 2 == 0))
    traces.append(("trace 5766 B dither (no 0xFF carriers)",
                   pmem.native_tiff(1024, 256, dither)))
    for name, tif in traces:
        t0 = time.perf_counter()
        s.write_trace(2, tif)
        dt = time.perf_counter() - t0
        t0 = time.perf_counter()
        back = s.read_trace(2, timeout=60)
        rd = time.perf_counter() - t0
        ok = back is not None and pmem.decode_native(back)[2] == pmem.decode_native(tif)[2]
        row("C", f"write_trace {name}", dt, len(tif), "pixels OK" if ok else "PIXELS WRONG")
        row("C", f"read_trace after {name}", rd, len(back or b""))
    rnd = random.Random(5)
    noise = pmem.frame_from_fn(lambda x, y: rnd.random() < 0.5)
    pics = [("small (sine line)", pmem.frame_from_fn(
                lambda x, y: abs(y - 128 - 90 * math.sin(x / 70)) < 1.5)),
            ("sparse 180 rows", pmem.frame_from_fn(
                lambda x, y: 20 <= y < 200 and 100 <= x < 900 and (x * 7 + y * 13) % 5 == 0)),
            ("noise full screen", noise),
            ("dither 40 rows", dither)]
    for name, raw in pics:
        size = len(pmem.native_tiff(1024, 256, raw))
        t0 = time.perf_counter()
        used = s.write_picture(raw)
        dt = time.perf_counter() - t0
        ok = s.screen_frame() == raw
        row("C", f"write_picture {name}", dt, size,
            f"memories {used}, {'screen OK' if ok else 'SCREEN WRONG'}")


def environment(s, skill):
    env = {"os": platform.platform(), "python": sys.version.split()[0],
           "idn": s.idn(), "transport": type(s.transport).__name__,
           "port": getattr(s.transport, "port", "?")}
    if hasattr(s.transport, "baudrate"):
        env["baud"] = s.transport.baudrate
        env["fast_lf"] = getattr(s.transport, "fast_lf", None)
    try:
        import serial
        env["pyserial"] = serial.__version__
    except ImportError:
        pass
    try:
        import usb
        env["pyusb"] = usb.__version__
    except ImportError:
        pass
    h = hashlib.sha1()
    for f in ("scope.py", "pmem.py", "gpib_usb.py"):
        p = os.path.join(skill, f)
        if os.path.exists(p):
            h.update(open(p, "rb").read())
    env["skill_sha1"] = h.hexdigest()[:10]
    return env


def run(args):
    skill = os.path.abspath(args.skill)
    sys.path.insert(0, os.path.join(skill, "testbench"))
    sys.path.insert(1, skill)
    import scope_test as t
    from esp_repl import Repl, default_port
    from rig import Rig
    from scope import Scope
    try:
        import pmem
    except ImportError:             # a skill without pixel-memory writes
        pmem = None
    parts = [p for p in args.parts if p != "C" or pmem is not None]
    if "A" in parts or "B" in parts:
        t._roles(Rig())
        t.ESP = Repl(default_port())
        t.ESP.soft_reset()
        t.esp("import siggen")
        t.bench()
    t0 = time.perf_counter()
    s = Scope.connect(timeout=5)
    row("B", "connect (open + sync)", time.perf_counter() - t0)
    saved = {}
    try:
        s.transport.reset_input()
        s.errors()
        orig = s.state()
        env = environment(s, skill)
        print(f"run {args.label}: {env}", flush=True)
        if "C" in parts:
            for m in (0, 1, 2):
                saved[m] = s.read_trace(m, timeout=60)
                if saved[m]:
                    with open(os.path.join(args.out, f"{args.label}_pmem{m}_before.tif"), "wb") as f:
                        f.write(saved[m])
        if "A" in parts:
            part_a(s, t, args.max)
            s.restore_state(orig)
        if "B" in parts:
            part_b(s, t, orig)
            s.restore_state(orig)
        if "C" in parts:
            part_c(s, pmem, args.data)
    finally:
        if saved:
            s.command(":CDISplay")
            for m in (0, 1, 2):
                if saved[m]:
                    s.write_trace(m, saved[m])
            back = {m: s.read_trace(m, timeout=60) for m in (0, 1, 2)}
            print("PMEM0-2 put back:", all(
                saved[m] is None or (back[m] is not None and pmem.decode_native(back[m])[2]
                                     == pmem.decode_native(saved[m])[2])
                for m in (0, 1, 2)), flush=True)
            s.command(":CDISplay")
        s.restore_state(orig)
        after = s.state()
        print("setup restored:", {k for k in orig["settings"]
                                  if orig["settings"][k] != after["settings"].get(k)} or "exact",
              "| errors", s.errors(), flush=True)
        s.close()
        if t.ESP is not None:
            t.esp("siggen.quiet()")
            t.ESP.close()
    out = os.path.join(args.out, f"bench_{args.label}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"label": args.label, "when": time.strftime("%Y-%m-%d %H:%M"),
                   "env": env, "rows": rows}, f, indent=1)
    print("saved", out)


def cell(r):
    if r is None:
        return "-"
    s = r["s"]
    v = f"{s * 1e3:.0f} ms" if s < 1 else f"{s:.2f} s"
    if r.get("bytes") and s > 0.1:
        v += f" ({r['bytes'] / s / 1e3:.1f} kB/s)"
    if r.get("note") and "OK" not in r["note"]:
        v += f" {r['note']}"
    elif r.get("note", "").startswith("memories") and "[0]" not in r["note"]:
        v += f" {r['note'][:r['note'].index(']') + 1]}"
    return v


def table(paths):
    runs = [json.load(open(p, encoding="utf-8")) for p in paths]
    names = []
    for r in runs:
        names += [k for k in r["rows"] if k not in names]
    print("| operation | " + " | ".join(r["label"] for r in runs) + " |")
    print("|---|" + "---|" * len(runs))
    for n in sorted(names, key=lambda k: (k[0], names.index(k))):
        print(f"| {n} | " + " | ".join(cell(r["rows"].get(n)) for r in runs) + " |")
    print()
    print("| run | when | os | python | link | skill |")
    print("|---|---|---|---|---|---|")
    for r in runs:
        e = r.get("env", {})
        link = f"{e.get('transport', '?')} {e.get('port', '')}"
        if "baud" in e:
            link += f" {e['baud']} Bd, fast_lf {e.get('fast_lf')}"
        print(f"| {r['label']} | {r['when']} | {e.get('os', '?')} | {e.get('python', '?')} | "
              f"{link} | {e.get('skill_sha1', '?')} |")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--label", help="run name (default: <os>-<link>)")
    ap.add_argument("--skill", default=os.path.dirname(HERE),
                    help="skill directory to benchmark (default: this one)")
    ap.add_argument("--out", default=".", help="directory for bench_<label>.json")
    ap.add_argument("--data", default=os.path.join(HERE, "bench_data"),
                    help="the scope-made traces for part C")
    ap.add_argument("--parts", nargs="+", default=["A", "B", "C"], choices=["A", "B", "C"])
    ap.add_argument("--max", action="store_true", help="part A: also the MAXimum record")
    ap.add_argument("--table", nargs="+", metavar="JSON", help="print a Markdown table and exit")
    args = ap.parse_args()
    if args.table:
        table(args.table)
        return
    if not args.label:
        link = "gpib" if os.environ.get("AGILENT_SCOPE_PORT", "").startswith("gpib") else "rs232"
        args.label = f"{platform.system().lower()}-{link}"
    os.makedirs(args.out, exist_ok=True)
    run(args)


if __name__ == "__main__":
    main()
